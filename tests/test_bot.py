"""Unit tests that need no network access.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import indicators as ta
from bot.analysis import build_context
from bot.config import DEFAULTS, Config
from bot.models import Candle, Fill, now_ms
from bot.news import score_text
from bot.portfolio import Portfolio
from bot.risk import RiskManager
from bot.strategy import Ensemble


def make_config(**overrides) -> Config:
    import copy

    data = copy.deepcopy(DEFAULTS)
    data["market"]["symbols"] = ["BTCUSDT"]
    data["market"]["auto_scan"] = False
    data["news"]["feeds"] = []
    for dotted, value in overrides.items():
        parts = dotted.split("__")
        cur = data
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = value
    return Config(data)


def synthetic_candles(n: int = 1200, start: float = 100.0, seed: int = 7) -> list[Candle]:
    rng = random.Random(seed)
    price = start
    out: list[Candle] = []
    ts = now_ms() - n * 300_000
    for i in range(n):
        drift = 0.0004 * math.sin(i / 90.0)
        shock = rng.gauss(0, 0.004)
        open_ = price
        price = max(1e-6, price * (1 + drift + shock))
        high = max(open_, price) * (1 + abs(rng.gauss(0, 0.0015)))
        low = min(open_, price) * (1 - abs(rng.gauss(0, 0.0015)))
        vol = abs(rng.gauss(1000, 250))
        out.append(Candle(ts + i * 300_000, open_, high, low, price, vol))
    return out


class TestIndicators(unittest.TestCase):
    def test_rsi_bounds(self):
        closes = [c.close for c in synthetic_candles(300)]
        series = ta.rsi(closes, 14)
        valid = [v for v in series if v is not None]
        self.assertTrue(valid)
        self.assertTrue(all(0 <= v <= 100 for v in valid))

    def test_ema_length_and_warmup(self):
        closes = [float(i) for i in range(1, 101)]
        series = ta.ema(closes, 20)
        self.assertEqual(len(series), 100)
        self.assertIsNone(series[18])
        self.assertIsNotNone(series[19])
        self.assertGreater(series[-1], series[19])

    def test_atr_positive(self):
        candles = synthetic_candles(200)
        series = ta.atr(candles, 14)
        valid = [v for v in series if v is not None]
        self.assertTrue(valid)
        self.assertTrue(all(v > 0 for v in valid))

    def test_adx_range(self):
        candles = synthetic_candles(400)
        adx, pdi, mdi = ta.adx(candles, 14)
        valid = [v for v in adx if v is not None]
        self.assertTrue(valid)
        self.assertTrue(all(0 <= v <= 100 for v in valid))

    def test_bollinger_ordering(self):
        closes = [c.close for c in synthetic_candles(200)]
        mid, up, lo, width, pctb = ta.bollinger(closes, 20)
        for i in range(20, len(closes)):
            self.assertLessEqual(lo[i], mid[i])
            self.assertLessEqual(mid[i], up[i])

    def test_donchian_excludes_current_bar(self):
        candles = synthetic_candles(100)
        up, lo, mid = ta.donchian(candles, 20)
        i = 50
        expected_high = max(c.high for c in candles[i - 20 : i])
        self.assertAlmostEqual(up[i], expected_high)


class TestAnalysis(unittest.TestCase):
    def test_build_context(self):
        candles = synthetic_candles(400)
        ctx = build_context("BTCUSDT", candles, sentiment=0.1)
        self.assertEqual(ctx.symbol, "BTCUSDT")
        self.assertEqual(ctx.price, candles[-1].close)
        self.assertIn(ctx.regime, {"trend_up", "trend_down", "range", "high_vol", "neutral"})
        self.assertIsNotNone(ctx.last("atr14"))

    def test_ensemble_produces_score(self):
        cfg = make_config()
        ensemble = Ensemble(cfg)
        ctx = build_context("BTCUSDT", synthetic_candles(400), sentiment=0.0)
        result = ensemble.evaluate(ctx)
        self.assertGreaterEqual(result.score, -1.0)
        self.assertLessEqual(result.score, 1.0)
        self.assertTrue(result.votes)
        self.assertGreater(result.threshold, 0)


class TestRisk(unittest.TestCase):
    def test_sizing_respects_caps(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        pf = Portfolio(1000.0, 0.1, "paper")
        sizing = risk.size(pf, {"BTCUSDT": 100.0}, "BTCUSDT", 100.0, atr=1.0)
        self.assertTrue(sizing.ok, sizing.reason)
        self.assertLessEqual(sizing.notional, 1000.0 * 0.40 + 1e-9)
        self.assertLessEqual(sizing.notional, pf.cash)

    def test_rejects_thin_edge(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        pf = Portfolio(1000.0, 0.1, "paper")
        # ATR of 0.01 on a $100 coin -> 0.02% stop, far below 0.3% costs
        sizing = risk.size(pf, {"BTCUSDT": 100.0}, "BTCUSDT", 100.0, atr=0.01)
        self.assertFalse(sizing.ok)
        self.assertIn("edge", sizing.reason)

    def test_rejects_below_min_notional(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        pf = Portfolio(2.0, 0.1, "paper")  # tiny wallet
        sizing = risk.size(pf, {"BTCUSDT": 100.0}, "BTCUSDT", 100.0, atr=1.0)
        # notional would be ~1.7 -> allowed; with $1 wallet it should fail
        # A $0.05 wallet cannot meet the 0.1 USDT bot floor
        pf_small = Portfolio(0.05, 0.1, "paper")
        sizing_small = risk.size(pf_small, {"BTCUSDT": 100.0}, "BTCUSDT", 100.0, atr=1.0)
        self.assertFalse(sizing_small.ok)
        self.assertIn("minimum", sizing_small.reason)

    def test_daily_loss_limit_halts(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        pf = Portfolio(1000.0, 0.1, "paper")
        pf.day_start_equity = 1000.0
        pf.cash = 900.0
        ok, reason = risk.check_portfolio(pf, {"BTCUSDT": 100.0})
        self.assertFalse(ok)
        self.assertTrue(pf.halted_today)

    def test_build_position_targets(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        pos = risk.build_position("BTCUSDT", 1.0, 100.0, 98.0, 0.1, 0.5, "test")
        self.assertAlmostEqual(pos.risk_per_unit, 2.0)
        self.assertAlmostEqual(pos.take_profits[0], 102.0)
        self.assertAlmostEqual(pos.take_profits[1], 105.0)
        self.assertAlmostEqual(pos.r_multiple(102.0), 1.0)


class TestPortfolio(unittest.TestCase):
    def test_buy_and_sell_accounting(self):
        pf = Portfolio(1000.0, 0.1, "paper")
        fill = Fill("BTCUSDT", "BUY", 1.0, 100.0, 100.0, 0.1, now_ms())
        pos = __import__("bot.risk", fromlist=["RiskManager"]).RiskManager(make_config()).build_position(
            "BTCUSDT", 1.0, 100.0, 98.0, 0.1, 0.5, "t"
        )
        pf.add_position(pos, fill)
        self.assertAlmostEqual(pf.cash, 899.9)

        sell = Fill("BTCUSDT", "SELL", 1.0, 110.0, 110.0, 0.11, now_ms())
        record = pf.reduce_position("BTCUSDT", 1.0, sell, "tp")
        self.assertIsNotNone(record)
        self.assertAlmostEqual(pf.cash, 1009.79, places=6)
        self.assertAlmostEqual(record.pnl, 9.79, places=6)
        self.assertNotIn("BTCUSDT", pf.positions)

    def test_partial_close(self):
        pf = Portfolio(1000.0, 0.1, "paper")
        risk = RiskManager(make_config())
        pos = risk.build_position("BTCUSDT", 2.0, 100.0, 98.0, 0.2, 0.5, "t")
        pf.add_position(pos, Fill("BTCUSDT", "BUY", 2.0, 100.0, 200.0, 0.2, now_ms()))
        sell = Fill("BTCUSDT", "SELL", 1.0, 105.0, 105.0, 0.105, now_ms())
        record = pf.reduce_position("BTCUSDT", 1.0, sell, "tp1")
        self.assertIsNone(record)
        self.assertIn("BTCUSDT", pf.positions)
        self.assertAlmostEqual(pf.positions["BTCUSDT"].qty, 1.0)

    def test_state_roundtrip(self):
        import tempfile

        pf = Portfolio(500.0, 0.1, "paper")
        risk = RiskManager(make_config())
        pos = risk.build_position("BTCUSDT", 1.0, 100.0, 98.0, 0.1, 0.5, "t")
        pf.add_position(pos, Fill("BTCUSDT", "BUY", 1.0, 100.0, 100.0, 0.1, now_ms()))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            pf.save(path)
            loaded = Portfolio.load(path, 0.0, 0.1, "paper")
            self.assertIn("BTCUSDT", loaded.positions)
            self.assertAlmostEqual(loaded.cash, pf.cash)
            self.assertAlmostEqual(loaded.positions["BTCUSDT"].entry_price, 100.0)


class TestNews(unittest.TestCase):
    def test_positive(self):
        score, matched = score_text("Bitcoin surges to a new all-time high as ETF approval sparks rally")
        self.assertGreater(score, 0.2)
        self.assertTrue(matched)

    def test_negative(self):
        score, _ = score_text("Exchange hacked, funds stolen in major breach, prices plunge")
        self.assertLess(score, -0.3)

    def test_negation(self):
        positive, _ = score_text("SEC approves the ETF")
        negative, _ = score_text("SEC denies the ETF approval")
        self.assertGreater(positive, negative)

    def test_neutral(self):
        score, matched = score_text("Company announces quarterly earnings call on Tuesday")
        self.assertEqual(score, 0.0)
        self.assertFalse(matched)


class TestBacktest(unittest.TestCase):
    def test_backtest_runs(self):
        from bot.backtest import Backtester

        cfg = make_config()
        cfg.set("strategy.warmup_bars", 210)
        cfg.set("risk.min_edge_multiple", 0.0)  # allow trades on synthetic data
        tester = Backtester(cfg)
        candles = synthetic_candles(1400)
        result = tester.run_symbol("BTCUSDT", candles, 1000.0)
        self.assertEqual(result.symbol, "BTCUSDT")
        self.assertTrue(math.isfinite(result.return_pct))
        self.assertGreaterEqual(result.trades, 0)
        self.assertTrue(result.equity_curve)

    def test_backtest_rejects_short_history(self):
        from bot.backtest import Backtester

        tester = Backtester(make_config())
        with self.assertRaises(ValueError):
            tester.run_symbol("BTCUSDT", synthetic_candles(50), 1000.0)


if __name__ == "__main__":
    unittest.main()
