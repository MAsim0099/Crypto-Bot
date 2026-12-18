"""Engine wiring test: entry -> bookkeeping -> management -> exit.

Uses the backtest simulator and a fake market state, so no network and no real orders.
"""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from futures_bot.config import DEFAULTS, Config
from futures_bot.engine import FuturesEngine
from futures_bot.execution import BacktestBroker
from futures_bot.models import (
    Candle, Contract, FundingInfo, MarketState, NewsView, StrategySignal, Ticker,
    TradeRecord, now_ms,
)
from futures_bot.strategies import Selection


def make_config(state_dir: str) -> Config:
    data = copy.deepcopy(DEFAULTS)
    data["mode"] = "live"
    data["engine"]["state_dir"] = state_dir
    data["engine"]["db_path"] = str(Path(state_dir) / "test.db")
    data["engine"]["control_path"] = str(Path(state_dir) / "control.json")
    data["engine"]["starting_balance"] = 25.0
    data["market"]["exclude_base_keywords"] = ["STOCK"]
    data["telegram"]["enabled"] = False
    return Config(data)


def cheap_contract() -> Contract:
    return Contract(
        symbol="TINY_USDT", base="TINY", quote="USDT", settle="USDT",
        contract_size=1.0, min_vol=1, max_vol=1_000_000, vol_unit=1,
        price_unit=0.001, price_scale=3, vol_scale=0, min_leverage=1,
        max_leverage=20, taker_fee=0.0002, maker_fee=0.0, mmr=0.005,
        imr=0.05, state=0,
    )


class FakeMarket:
    def __init__(self, contract: Contract):
        self._contract = contract
        self._ticker = Ticker(
            symbol=contract.symbol, last=1.0, bid=0.9999, ask=1.0001,
            volume24=1_000_000, amount24=10_000_000, hold_vol=1_000_000,
            high24=1.05, low24=0.95, rise_fall_rate=0.01,
            funding_rate=0.0001, index_price=1.0, fair_price=1.0, ts=now_ms(),
        )

    def contract(self, symbol):
        return self._contract if symbol == self._contract.symbol else None

    def ticker(self, symbol):
        return self._ticker if symbol == self._contract.symbol else None


def state_for(contract: Contract, price: float = 1.0) -> MarketState:
    ticker = Ticker(
        symbol=contract.symbol, last=price, bid=price * 0.9999, ask=price * 1.0001,
        volume24=1_000_000, amount24=10_000_000, hold_vol=1_000_000,
        high24=price * 1.05, low24=price * 0.95, rise_fall_rate=0.01,
        funding_rate=0.0001, index_price=price, fair_price=price, ts=now_ms(),
    )
    candles = [
        Candle(ts=now_ms() - (150 - i) * 300_000, open=price, high=price,
               low=price, close=price, volume=1.0)
        for i in range(150)
    ]
    return MarketState(
        symbol=contract.symbol, contract=contract, ticker=ticker,
        candles={"Min5": candles}, primary_interval="Min5",
        ind={"atr14": [price * 0.01] * 150, "atr_pct": [1.0] * 150},
        regime="trend", regime_strength=0.6, structure={}, patterns=[],
        orderbook=None,
        funding=FundingInfo(
            symbol=contract.symbol, rate=0.0001, max_rate=0.0018,
            min_rate=-0.0018, collect_cycle=8,
            next_settle_time=now_ms() + 3_600_000, index_price=price,
            fair_price=price, ts=now_ms(),
        ),
        oi_change_pct=0.0, news=NewsView(), ts=now_ms(),
        extra={"htf_trend": 0.2, "fast_trend": 0.2},
    )


class TestEngineLifecycle(unittest.TestCase):
    def test_entry_then_exit_books_a_trade(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            contract = cheap_contract()
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            engine.market = FakeMarket(contract)
            engine._prices = {contract.symbol: 1.0}
            engine._contract_count = 1

            state = state_for(contract)
            signal = StrategySignal(
                strategy="test", side="LONG", score=0.9, confidence=0.8,
                stop_pct=1.0, reward_risk=2.0, reasons=["test setup"], ts=now_ms(),
            )
            selection = Selection(
                signal=signal, score=0.9, side="LONG", reasons=["test setup"],
            )
            from futures_bot.agents.central import Ensemble

            ensemble = Ensemble(side="LONG", score=0.8, confidence=0.8,
                                reasons=["agents agree"])
            opened = engine._open_from_selection(state, ensemble, selection)
            self.assertTrue(opened, "risk should accept a 25 USDT cheap contract")
            self.assertIn(contract.symbol, engine.pf.positions)
            pos = engine.pf.positions[contract.symbol]
            self.assertGreater(pos.vol, 0)
            self.assertGreater(pos.margin, 0)
            self.assertLess(pos.stop, pos.entry_price)
            self.assertGreater(pos.take_profit, pos.entry_price)

            # move the mark up, then close through the same code path
            engine._prices[contract.symbol] = 1.02
            record = engine._close_position(pos, 1.02, "unit test exit")
            self.assertIsNotNone(record)
            self.assertGreater(record.pnl, 0)
            self.assertEqual(len(engine.pf.positions), 0)
            rows = engine.db.recent_trades()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["symbol"], contract.symbol)
            self.assertAlmostEqual(engine.pf.equity(engine._prices), engine.pf.balance, places=6)
            engine.db.close()

    def test_engine_passes_strategy_to_repeated_stop_out_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            contract = cheap_contract()
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            engine.market = FakeMarket(contract)
            engine._prices = {contract.symbol: 1.0}
            engine._contract_count = 1

            state = state_for(contract)
            signal = StrategySignal(
                strategy="liquidity_sweep", side="LONG", score=0.9, confidence=0.8,
                stop_pct=1.0, reward_risk=2.0, reasons=["test setup"], ts=now_ms(),
            )
            selection = Selection(
                signal=signal, score=0.9, side="LONG", reasons=["test setup"],
            )
            from futures_bot.agents.central import Ensemble

            ensemble = Ensemble(side="LONG", score=0.8, confidence=0.8,
                                reasons=["agents agree"])
            for _ in range(2):
                engine.pf.trades.append(TradeRecord(
                    symbol=contract.symbol, side="LONG", strategy="liquidity_sweep",
                    vol=1.0, notional=1.0, leverage=20, entry_price=1.0,
                    exit_price=0.99, opened_ts=now_ms() - 120_000,
                    closed_ts=now_ms() - 60_000, pnl=-0.02, fees=0.001,
                    funding=0.0, pnl_pct=-1.0, reason="stop hit at 0.99, R -1.02",
                ))
            opened = engine._open_from_selection(state, ensemble, selection)
            self.assertFalse(opened)
            self.assertNotIn(contract.symbol, engine.pf.positions)
            vetoes = [
                row["message"] for row in engine.db._query(
                    "SELECT message FROM events WHERE kind='risk_veto' ORDER BY id DESC LIMIT 1"
                )
            ]
            self.assertTrue(vetoes and "consecutive stop-outs" in vetoes[0], vetoes)
            engine.db.close()


class TestLiveRiskLimits(unittest.TestCase):
    def test_day_baseline_uses_live_balance_not_stale_one_usdt(self):
        from futures_bot.util import utc_day

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            try:
                engine.pf.balance = 3.78987075
                engine.pf.peak_equity = 10.00555523
                engine.pf.daily = {
                    utc_day(): {"pnl": -6.21488448, "trades": 2.0, "start_equity": 1.0}
                }
                engine._sync_day_baseline()
                start = engine.pf.daily[utc_day()]["start_equity"]
                self.assertAlmostEqual(start, 10.00475523, places=5)
                day_pct = engine.pf.realized_today() / start * 100.0
                self.assertAlmostEqual(day_pct, -62.12, places=1)
            finally:
                engine.db.close()

    def test_raised_limits_unblock_entry_after_loss(self):
        from futures_bot.models import Sizing
        from futures_bot.risk import RiskManager
        from futures_bot.util import utc_day

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            contract = cheap_contract()
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            try:
                engine.pf.balance = 3.78987075
                engine.pf.peak_equity = 10.00555523
                engine.pf.daily = {
                    utc_day(): {
                        "pnl": -6.21488448, "trades": 2.0,
                        "start_equity": 10.00475523,
                    }
                }
                state = state_for(contract)
                sizing = Sizing(ok=True, symbol=contract.symbol, side="SHORT",
                                vol=1, notional=0.5, margin=0.05, leverage=10)
                old_risk = RiskManager(cfg)
                self.assertFalse(
                    old_risk.can_enter(state, "SHORT", sizing, engine.pf).ok,
                    "default 12% daily / 25% drawdown limits should still veto",
                )
                cfg.set("risk.daily_loss_limit_pct", 70.0)
                cfg.set("risk.max_drawdown_pct", 70.0)
                new_risk = RiskManager(cfg)
                check = new_risk.can_enter(state, "SHORT", sizing, engine.pf)
                self.assertTrue(check.ok, check.reason)
            finally:
                engine.db.close()

    def test_dashboard_override_file_hot_reloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            try:
                self.assertEqual(engine.risk.daily_loss_pct, 12.0)
                override = Path(tmp) / "overrides.json"
                override.write_text(
                    '{"risk.daily_loss_limit_pct": 70.0,'
                    ' "risk.max_drawdown_pct": 70.0,'
                    ' "strategy.entry_score": 0.5}',
                    encoding="utf-8",
                )
                engine._refresh_overrides()
                self.assertEqual(engine.risk.daily_loss_pct, 70.0)
                self.assertEqual(engine.risk.max_drawdown_pct, 70.0)
                self.assertEqual(engine.risk.consecutive_limit, 4)
                self.assertAlmostEqual(engine.entry_score, 0.5)
            finally:
                engine.db.close()

    def test_withdrawal_is_not_counted_as_drawdown_or_daily_loss(self):
        from futures_bot.models import Sizing
        from futures_bot.risk import RiskManager
        from futures_bot.util import utc_day

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            cfg.set("risk.daily_loss_limit_pct", 70.0)
            cfg.set("risk.max_drawdown_pct", 70.0)
            cfg.set("risk.consecutive_loss_limit", 10)
            contract = cheap_contract()
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            try:
                # Book began at 10.0 USDT; 6.2 lost trading, then 1.5 withdrawn.
                engine.pf.balance = 2.3
                engine.pf.peak_equity = 10.0
                engine.pf.net_withdrawals = 1.5
                engine.pf.daily = {
                    utc_day(): {"pnl": -6.2, "trades": 7.0, "start_equity": 10.0}
                }
                state = state_for(contract)
                sizing = Sizing(
                    ok=True, symbol=contract.symbol, side="SHORT",
                    vol=1, notional=0.5, margin=0.05, leverage=10,
                )
                check = RiskManager(cfg).can_enter(state, "SHORT", sizing, engine.pf)
                self.assertTrue(check.ok, check.reason)
                self.assertAlmostEqual(engine.pf.drawdown_pct(2.3), 62.0, places=6)
                engine._sync_day_baseline()
                self.assertAlmostEqual(engine.pf.day_start_equity, 10.0, places=6)
            finally:
                engine.db.close()


class TestExternalCloseBooking(unittest.TestCase):
    def test_manual_close_is_booked_from_exchange_history(self):
        from futures_bot.models import Account, Position

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp)
            engine = FuturesEngine(cfg, broker=BacktestBroker(cfg))
            try:
                contract = cheap_contract()
                pos = Position(
                    symbol=contract.symbol, side="LONG", vol=2.0, entry_price=100.0,
                    leverage=10, margin=20.0, stop=98.0, take_profit=103.0,
                    opened_ts=1797499000000, initial_stop=98.0, initial_vol=2.0,
                    peak_price=100.0, trough_price=100.0, liquidation_price=90.0,
                    position_id=555, strategy="trend_pullback", mode="live",
                )
                pos.set_contract_size(contract.contract_size)
                engine.pf.positions[pos.symbol] = pos
                engine.pf.balance = 100.0
                engine.pf.consecutive_losses = 2
                close_row = {
                    "orderId": "1", "symbol": contract.symbol, "side": 4,
                    "state": 3, "dealVol": 2.0, "dealAvgPrice": 101.0,
                    "takerFee": 0.02, "makerFee": 0.0,
                    "createTime": 1797499200000,
                    "externalOid": "_m_test_manual_close", "positionId": 555,
                }
                engine.broker.external_close_orders = lambda p, known_oids=None: [close_row]
                engine.broker.account = lambda: Account(
                    equity=100.0, available=100.0, position_margin=0.0,
                    frozen=0.0, unrealized=0.0,
                )

                self.assertTrue(engine._book_external_close(pos))
                self.assertNotIn(contract.symbol, engine.pf.positions)
                self.assertEqual(engine.pf.consecutive_losses, 0)
                rows = engine.db.recent_trades()
                self.assertEqual(len(rows), 1)
                expected = (101.0 - 100.0) * 2.0 * contract.contract_size - 0.02
                self.assertAlmostEqual(rows[0]["pnl"], expected, places=6)
                self.assertIn("exchange history", rows[0]["reason"])
                self.assertEqual(rows[0]["external_oid"], "_m_test_manual_close")
                # balance is re-synced from the exchange, no double count
                self.assertAlmostEqual(engine.pf.balance, 100.0, places=6)
            finally:
                engine.db.close()


class TestSingleInstance(unittest.TestCase):
    def test_second_engine_lock_is_rejected(self):
        from futures_bot.engine import (
            EngineAlreadyRunning, _acquire_engine_lock, _release_engine_lock,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "engine.lock"
            fd = _acquire_engine_lock(path)
            try:
                with self.assertRaises(EngineAlreadyRunning):
                    _acquire_engine_lock(path)
            finally:
                _release_engine_lock(fd)
            fd2 = _acquire_engine_lock(path)
            _release_engine_lock(fd2)


if __name__ == "__main__":
    unittest.main()
