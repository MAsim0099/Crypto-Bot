"""Offline tests for the futures package. No network, no real orders.

    python -m unittest tests.test_futures -v
"""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from futures_bot.config import DEFAULTS, Config
from futures_bot.database import Database
from futures_bot.exchange.client import MexcFuturesError
from futures_bot.exchange.market import MarketData
from futures_bot.execution import BrokerError, LiveBroker
from futures_bot.models import (
    Candle, Contract, Fill, Position, Ticker, TradeRecord, now_ms,
)
from futures_bot.portfolio import Portfolio
from futures_bot.preflight import Preflight
from futures_bot.risk import RiskManager
from futures_bot.scanner import Scanner


def make_config(**overrides) -> Config:
    data = copy.deepcopy(DEFAULTS)
    data["market"]["exclude_base_keywords"] = ["STOCK"]
    data["engine"]["starting_balance"] = 1.0
    data["exchange"]["fill_timeout_sec"] = 2
    for dotted, value in overrides.items():
        parts = dotted.split("__")
        cur = data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value
    return Config(data)


def btc_contract(**changes) -> Contract:
    base = dict(
        symbol="BTC_USDT", base="BTC", quote="USDT", settle="USDT",
        contract_size=0.0001, min_vol=1, max_vol=10000, vol_unit=1,
        price_unit=0.1, price_scale=1, vol_scale=0, min_leverage=1,
        max_leverage=500, taker_fee=0.0002, maker_fee=0.0, mmr=0.005,
        imr=0.002, state=0,
    )
    base.update(changes)
    return Contract(**base)


def long_position(price: float = 60000.0, vol: float = 10.0) -> Position:
    pos = Position(
        symbol="BTC_USDT", side="LONG", vol=vol, entry_price=price,
        leverage=20, margin=vol * 0.0001 * price / 20, stop=price * 0.99,
        take_profit=price * 1.02, opened_ts=now_ms() - 60_000,
        initial_stop=price * 0.99, initial_vol=vol, peak_price=price,
        trough_price=price, strategy="test", mode="live",
    )
    pos.set_contract_size(0.0001)
    return pos


class FakeMarket:
    def __init__(self, contract: Contract):
        self._contract = contract
        self._ticker = Ticker(
            symbol=contract.symbol, last=60000.0, bid=59999.9, ask=60000.1,
            volume24=1000, amount24=50_000_000, hold_vol=1_000_000, high24=61000,
            low24=58000, rise_fall_rate=0.02, funding_rate=0.0001,
            index_price=60000, fair_price=60000, ts=now_ms(),
        )

    def contract(self, symbol):
        return self._contract if symbol.upper() == self._contract.symbol else None

    def ticker(self, symbol):
        return self._ticker if symbol.upper() == self._contract.symbol else None

    def eligible_contracts(self):
        return {self._contract.symbol: self._contract}

    def tickers(self):
        return {self._contract.symbol: self._ticker}


class FakeHttpClient:
    """Minimal stand-in for MexcFuturesClient used by the live broker."""

    def __init__(self, contract: Contract | None = None):
        self.contract = contract or btc_contract()
        self.orders: dict[str, dict] = {}
        self.placed: list[dict] = []
        self.ambiguous_once = False
        self.order_states: list[dict] = []
        self.cancelled: list = []
        self.has_credentials = True

    # public / signing surface
    def ping(self):
        return True

    def sync_time(self):
        return now_ms()

    def contract_details(self, symbol=None, refresh=False):
        return [{
            "symbol": self.contract.symbol, "baseCoin": "BTC", "quoteCoin": "USDT",
            "settleCoin": "USDT", "contractSize": self.contract.contract_size,
            "minVol": self.contract.min_vol, "maxVol": self.contract.max_vol,
            "volUnit": self.contract.vol_unit, "priceUnit": self.contract.price_unit,
            "priceScale": self.contract.price_scale, "volScale": self.contract.vol_scale,
            "minLeverage": self.contract.min_leverage,
            "maxLeverage": self.contract.max_leverage,
            "takerFeeRate": self.contract.taker_fee,
            "makerFeeRate": self.contract.maker_fee,
            "maintenanceMarginRate": self.contract.mmr,
            "initialMarginRate": self.contract.imr,
            "state": 0, "apiAllowed": True,
        }]

    # account
    def assets(self):
        return [{
            "currency": "USDT", "equity": 1.0, "availableBalance": 1.0,
            "positionMargin": 0.0, "frozenBalance": 0.0, "unrealized": 0.0,
        }]

    def account_snapshot(self, currency="USDT"):
        return self.assets()[0]

    def asset(self, currency="USDT"):
        return self.assets()[0]

    def open_positions(self, symbol=None):
        return []

    def open_orders(self, symbol=None):
        return []

    def position_mode(self):
        return 1

    def set_position_mode(self, mode):
        return True

    def change_leverage(self, symbol, leverage, position_type=None,
                        open_type=1, position_id=0):
        return True

    def get_leverage(self, symbol):
        return [{"symbol": symbol, "leverage": 20}]

    def place_order(self, payload):
        self.placed.append(dict(payload))
        oid = payload.get("externalOid", "")
        if self.ambiguous_once:
            # the order really reached the exchange but the response was lost
            self.ambiguous_once = False
            self.orders[oid] = self._order(payload, state=3, deal_vol=payload["vol"])
            raise MexcFuturesError("timeout", ambiguous=True)
        self.orders[oid] = self._order(payload, state=2, deal_vol=0)
        return "order-1"

    def _order(self, payload, state=3, deal_vol=0.0, avg=60000.0):
        return {
            "symbol": payload["symbol"], "orderId": "order-1",
            "externalOid": payload.get("externalOid", ""), "state": state,
            "dealVol": deal_vol, "dealAvgPrice": avg if deal_vol else 0.0,
            "price": payload.get("price", avg),
            "takerFee": deal_vol * 0.0001 * avg * 0.0002 if deal_vol else 0.0,
            "makerFee": 0.0, "profit": 0.0, "feeCurrency": "USDT",
        }

    def order_by_external(self, symbol, external_oid):
        order = self.orders.get(external_oid)
        if order is None:
            raise MexcFuturesError("order not found", code=2007)
        # simple state machine: queued orders complete after one poll
        if order.get("state") == 2:
            order = dict(order)
            order["state"] = 3
            order["dealVol"] = next(
                (p["vol"] for p in self.placed if p.get("externalOid") == external_oid), 0
            )
            order["dealAvgPrice"] = 60000.0
            order["takerFee"] = order["dealVol"] * 60000.0 * 0.0001 * 0.0002
            self.orders[external_oid] = order
        return order

    def cancel_orders(self, order_ids):
        self.cancelled.extend(order_ids)
        return [{"orderId": oid, "success": True} for oid in order_ids]


# ---------------------------------------------------------------------------
class TestPortfolio(unittest.TestCase):
    def test_long_round_trip_books_pnl(self):
        pf = Portfolio(starting_balance=10.0, mode="backtest")
        pos = long_position(price=60000, vol=10)
        pf.open_position(pos, entry_fee=0.12)
        self.assertAlmostEqual(pf.balance, 9.88, places=6)

        fill = Fill(
            symbol="BTC_USDT", action="CLOSE_LONG", vol=10, price=60600,
            fee=0.1212, ts=now_ms(), simulated=True,
        )
        record = pf.reduce_position("BTC_USDT", 10, fill, "take profit")
        self.assertIsNotNone(record)
        # gross = 600 * 10 * 0.0001 = 0.60; minus exit fee 0.1212 minus entry fee 0.12
        self.assertAlmostEqual(record.pnl, 0.60 - 0.1212 - 0.12, places=6)
        self.assertAlmostEqual(pf.balance, 9.88 + 0.60 - 0.1212, places=6)
        self.assertNotIn("BTC_USDT", pf.positions)
        self.assertEqual(len(pf.trades), 1)

    def test_short_round_trip(self):
        pf = Portfolio(starting_balance=10.0)
        pos = long_position(price=60000, vol=10)
        pos.side = "SHORT"
        pf.open_position(pos, entry_fee=0.0)
        fill = Fill(
            symbol="BTC_USDT", action="CLOSE_SHORT", vol=10, price=59400,
            fee=0.0, ts=now_ms(),
        )
        record = pf.reduce_position("BTC_USDT", 10, fill, "target")
        self.assertAlmostEqual(record.pnl, 0.60, places=6)

    def test_partial_close_keeps_position(self):
        pf = Portfolio(starting_balance=10.0)
        pf.open_position(long_position(price=60000, vol=10), 0.0)
        fill = Fill(symbol="BTC_USDT", action="CLOSE_LONG", vol=4, price=60300,
                    fee=0.0, ts=now_ms())
        record = pf.reduce_position("BTC_USDT", 4, fill, "partial")
        self.assertIsNone(record)
        self.assertAlmostEqual(pf.positions["BTC_USDT"].vol, 6.0)
        self.assertAlmostEqual(pf.realized_today(), 0.12, places=6)

    def test_persistence_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "portfolio.json"
            pf = Portfolio(starting_balance=5.0)
            pf.open_position(long_position(), 0.0)
            pf.save(path)
            loaded = Portfolio.load(path)
            self.assertAlmostEqual(loaded.starting_balance, 5.0)
            self.assertIn("BTC_USDT", loaded.positions)
            self.assertAlmostEqual(loaded.positions["BTC_USDT"]._contract_size, 0.0001)


class TestRisk(unittest.TestCase):
    def test_leverage_reduced_when_stop_is_near_liquidation(self):
        risk = RiskManager(make_config())
        choice = risk.choose_leverage(btc_contract(max_leverage=500), stop_pct=0.5)
        self.assertLess(choice.leverage, 500)
        self.assertTrue(choice.reduced)

    def test_sizing_uses_stop_distance_and_succeeds_for_cheap_contract(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        contract = btc_contract(
            symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1,
            max_leverage=50, taker_fee=0.0002, mmr=0.005,
        )
        state = _state(contract, price=1.0)
        sizing = risk.plan(state, "LONG", equity=1.0, available=1.0, stop_pct=1.0)
        self.assertTrue(sizing.ok, sizing.reason)
        self.assertGreaterEqual(sizing.vol, contract.min_vol)

    def test_sizing_rejects_unaffordable_exchange_minimum(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        state = _state(btc_contract(), price=60000.0)
        sizing = risk.plan(state, "LONG", equity=1.0, available=1.0, stop_pct=1.0)
        self.assertFalse(sizing.ok)
        self.assertIn("minimum", sizing.reason.lower())

    def test_daily_loss_veto(self):
        cfg = make_config()
        risk = RiskManager(cfg)
        contract = btc_contract(symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1)
        state = _state(contract, price=1.0)
        pf = Portfolio(starting_balance=1.0)
        pf.note_realized(-0.5)
        sizing = risk.plan(state, "LONG", 1.0, 1.0, 1.0)
        # with 1 USDT the minimum is unaffordable, so use a permissive sizing clone
        sizing.ok = True
        sizing.notional = 1.0
        sizing.margin = 0.05
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0})
        self.assertFalse(check.ok)
        self.assertIn("daily loss", check.reason)

    # -- same-setup stop-out breaker -------------------------------------
    def _combo(self):
        risk = RiskManager(make_config())
        contract = btc_contract(
            symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1,
            max_leverage=50, taker_fee=0.0002, mmr=0.005,
        )
        state = _state(contract, price=1.0)
        sizing = risk.plan(state, "LONG", equity=1.0, available=1.0, stop_pct=1.0)
        self.assertTrue(sizing.ok, sizing.reason)
        return risk, state, sizing

    def _seed_trade(self, pf, *, pnl, reason, closed_ts=None, symbol="TINY_USDT",
                    side="LONG", strategy="liquidity_sweep"):
        ts = now_ms() if closed_ts is None else int(closed_ts)
        pf.trades.append(TradeRecord(
            symbol=symbol, side=side, strategy=strategy, vol=1.0, notional=1.0,
            leverage=20, entry_price=1.0, exit_price=0.99,
            opened_ts=ts - 60_000, closed_ts=ts, pnl=pnl, fees=0.001,
            funding=0.0, pnl_pct=-1.0, reason=reason,
        ))

    def test_two_stop_outs_block_same_setup_for_today(self):
        risk, state, sizing = self._combo()
        pf = Portfolio(starting_balance=1.0)
        stop = "stop hit at 0.99, R -1.02"
        self._seed_trade(pf, pnl=-0.02, reason=stop)
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertTrue(check.ok, check.reason)
        self._seed_trade(pf, pnl=-0.02, reason=stop)
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertFalse(check.ok)
        self.assertIn("2 consecutive stop-outs", check.reason)
        self.assertIn("liquidity_sweep", check.reason)

    def test_take_profit_resets_stop_out_streak(self):
        risk, state, sizing = self._combo()
        pf = Portfolio(starting_balance=1.0)
        self._seed_trade(pf, pnl=-0.02, reason="stop hit at 0.99, R -1.02")
        self._seed_trade(pf, pnl=0.03, reason="take profit at 1.02, R +1.70")
        self._seed_trade(pf, pnl=-0.02, reason="stop hit at 0.99, R -1.02")
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertTrue(check.ok, check.reason)

    def test_non_stop_loss_resets_stop_out_streak(self):
        risk, state, sizing = self._combo()
        pf = Portfolio(starting_balance=1.0)
        self._seed_trade(pf, pnl=-0.02, reason="stop hit at 0.99, R -1.02")
        self._seed_trade(pf, pnl=-0.01, reason="time stop after 144 bars, R -0.40")
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertTrue(check.ok, check.reason)

    def test_other_strategy_or_side_is_not_blocked(self):
        risk, state, sizing = self._combo()
        pf = Portfolio(starting_balance=1.0)
        for _ in range(2):
            self._seed_trade(pf, pnl=-0.02, reason="stop hit at 0.99, R -1.02")
        other_strategy = risk.can_enter(
            state, "LONG", sizing, pf, {"TINY_USDT": 1.0}, strategy="mean_reversion",
        )
        self.assertTrue(other_strategy.ok, other_strategy.reason)
        other_side = risk.can_enter(
            state, "SHORT", sizing, pf, {"TINY_USDT": 1.0}, strategy="liquidity_sweep",
        )
        self.assertTrue(other_side.ok, other_side.reason)
        same = risk.can_enter(
            state, "LONG", sizing, pf, {"TINY_USDT": 1.0}, strategy="liquidity_sweep",
        )
        self.assertFalse(same.ok)

    def test_previous_day_stop_outs_do_not_block_today(self):
        risk, state, sizing = self._combo()
        pf = Portfolio(starting_balance=1.0)
        yesterday = now_ms() - 2 * 86_400_000
        for _ in range(2):
            self._seed_trade(pf, pnl=-0.02, reason="stop (price fallback)",
                             closed_ts=yesterday)
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertTrue(check.ok, check.reason)

    def test_zero_limit_disables_same_setup_breaker(self):
        risk = RiskManager(make_config(risk__same_setup_loss_limit=0))
        contract = btc_contract(
            symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1,
            max_leverage=50, taker_fee=0.0002, mmr=0.005,
        )
        state = _state(contract, price=1.0)
        sizing = risk.plan(state, "LONG", equity=1.0, available=1.0, stop_pct=1.0)
        pf = Portfolio(starting_balance=1.0)
        for _ in range(3):
            self._seed_trade(pf, pnl=-0.02, reason="stop hit at 0.99, R -1.02")
        check = risk.can_enter(state, "LONG", sizing, pf, {"TINY_USDT": 1.0},
                               strategy="liquidity_sweep")
        self.assertTrue(check.ok, check.reason)


class TestLiveBroker(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.contract = btc_contract()
        self.market = FakeMarket(self.contract)
        self.client = FakeHttpClient(self.contract)
        self.broker = LiveBroker(self.client, self.market, self.cfg)

    def test_open_confirms_fill_by_external_oid(self):
        fill = self.broker.open_position(
            "BTC_USDT", "LONG", 10, 60000, self.contract, 20,
        )
        self.assertFalse(fill.simulated)
        self.assertEqual(fill.deal_vol, 10)
        self.assertGreater(fill.fee, 0)
        oid = self.client.placed[0]["externalOid"]
        self.assertTrue(oid.startswith("fb"))
        self.assertEqual(self.client.orders[oid]["state"], 3)

    def test_ambiguous_post_is_resolved_not_retried(self):
        self.client.ambiguous_once = True
        fill = self.broker.open_position(
            "BTC_USDT", "LONG", 5, 60000, self.contract, 20,
        )
        self.assertEqual(fill.deal_vol, 5)
        self.assertEqual(len(self.client.placed), 1, "must not resubmit")

    def test_partial_fill_is_accepted(self):
        # patch the order state machine to end cancelled with a partial fill
        original = self.client.order_by_external

        def partial(symbol, oid):
            order = original(symbol, oid)
            order = dict(order)
            order["state"] = 4
            order["dealVol"] = 4.0
            order["dealAvgPrice"] = 60000.0
            return order

        self.client.order_by_external = partial
        fill = self.broker.open_position(
            "BTC_USDT", "LONG", 10, 60000, self.contract, 20,
        )
        self.assertEqual(fill.deal_vol, 4.0)

    def test_rejected_order_raises(self):
        self.client.order_by_external = lambda symbol, oid: {
            "externalOid": oid, "state": 5, "dealVol": 0.0,
            "errorCode": 6001,
        }
        with self.assertRaises(BrokerError):
            self.broker.open_position("BTC_USDT", "LONG", 10, 60000, self.contract, 20)

    def test_ioc_cancelled_exit_retries_once_with_wider_collar(self):
        original = self.client.place_order
        calls = {"n": 0}

        def place(payload):
            calls["n"] += 1
            if calls["n"] == 1:
                self.client.placed.append(dict(payload))
                oid = payload.get("externalOid", "")
                self.client.orders[oid] = {
                    **self.client._order(payload, state=4, deal_vol=0),
                    "errorCode": 18,
                }
                return "order-cancelled"
            return original(payload)

        self.client.place_order = place
        fill = self.broker.close_position("BTC_USDT", "LONG", 10, 60000, self.contract)
        self.assertEqual(fill.deal_vol, 10)
        self.assertFalse(fill.simulated)
        self.assertEqual(len(self.client.placed), 2)
        first, second = self.client.placed
        self.assertNotEqual(first["externalOid"], second["externalOid"])
        self.assertLess(second["price"], first["price"])

    def test_ioc_cancelled_exit_gives_up_after_one_retry(self):
        def place(payload):
            self.client.placed.append(dict(payload))
            oid = payload.get("externalOid", "")
            self.client.orders[oid] = {
                **self.client._order(payload, state=4, deal_vol=0),
                "errorCode": 18,
            }
            return "order-cancelled"

        self.client.place_order = place
        with self.assertRaises(BrokerError):
            self.broker.close_position("BTC_USDT", "LONG", 10, 60000, self.contract)
        self.assertEqual(len(self.client.placed), 2)

    def test_optional_disaster_stop_is_attached_wider_than_plan(self):
        cfg = make_config(exchange__attach_stop_loss=True)
        broker = LiveBroker(self.client, self.market, cfg)
        broker.open_position(
            "BTC_USDT", "LONG", 10, 60000, self.contract, 20,
            stop_price=59400,
        )
        payload = self.client.placed[-1]
        self.assertIn("stopLossPrice", payload)
        self.assertLess(payload["stopLossPrice"], 59400)
        self.assertGreater(payload["stopLossPrice"], 0)

    def test_close_reports_position_gone(self):
        def gone(payload):
            raise MexcFuturesError("position does not exist", code=2009)

        self.client.place_order = gone
        with self.assertRaises(Exception) as ctx:
            self.broker.close_position("BTC_USDT", "LONG", 10, 60000, self.contract)
        self.assertIn("position", str(ctx.exception).lower())

    def test_order_price_has_no_binary_float_noise(self):
        import json as _json

        self.contract.price_unit = 1e-5
        self.contract.price_scale = 5
        rounded = self.contract.round_price(0.16954000000000002, "nearest")
        self.assertEqual(_json.dumps(rounded), "0.16954")
        up = self.contract.round_price(0.16974000000000003 * 1.0008, "up")
        self.assertEqual(up, round(up, 5))
        self.assertLessEqual(len(str(up).split(".")[-1]), 5)


class TestScanner(unittest.TestCase):
    def test_rank_filters_and_scores(self):
        cfg = make_config()
        contract = btc_contract()
        market = FakeMarket(contract)
        # cheap, illiquid contract must be filtered out
        thin = btc_contract(symbol="THIN_USDT", base="THIN", contract_size=1.0,
                            min_vol=1, max_leverage=20)
        market.eligible_contracts = lambda: {
            contract.symbol: contract, thin.symbol: thin,
        }
        thin_ticker = Ticker(
            symbol="THIN_USDT", last=0.01, bid=0.0099, ask=0.0101,
            volume24=10, amount24=1000, hold_vol=0, high24=0.011,
            low24=0.009, rise_fall_rate=0.0, funding_rate=0.0,
            index_price=0.01, fair_price=0.01, ts=now_ms(),
        )
        base = market.tickers()
        market.tickers = lambda: {**base, "THIN_USDT": thin_ticker}
        ranked = Scanner(market, cfg).rank()
        self.assertEqual([c.symbol for c in ranked], ["BTC_USDT"])

    def test_spread_filter(self):
        cfg = make_config()
        cfg.set("market.max_spread_bps", 1)
        cfg.set("market.min_open_interest_usdt", 0)
        contract = btc_contract()
        market = FakeMarket(contract)
        market._ticker = Ticker(
            symbol="BTC_USDT", last=60000, bid=59900, ask=60100,
            volume24=1000, amount24=50_000_000, hold_vol=1_000_000,
            high24=61000, low24=58000, rise_fall_rate=0.02,
            funding_rate=0.0001, index_price=60000, fair_price=60000,
            ts=now_ms(),
        )
        self.assertEqual(Scanner(market, cfg).rank(), [])


class TestDatabase(unittest.TestCase):
    def test_trade_and_meta_round_trip(self):
        from futures_bot.models import TradeRecord

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                db.trade(TradeRecord(
                    symbol="BTC_USDT", side="LONG", strategy="test", vol=1,
                    notional=10, leverage=20, entry_price=100, exit_price=101,
                    opened_ts=1, closed_ts=2, pnl=0.9, fees=0.1, funding=0.0,
                    pnl_pct=9.0, reason="test", mode="live",
                ))
                rows = db.recent_trades()
                self.assertEqual(len(rows), 1)
                self.assertAlmostEqual(rows[0]["pnl"], 0.9)
                stats = db.trade_stats()
                self.assertEqual(stats["trades"], 1)
                self.assertAlmostEqual(stats["win_rate"], 100.0)
                db.set_meta("flag", {"a": 1})
                self.assertEqual(db.get_meta("flag"), {"a": 1})
            finally:
                db.close()


class TestClientSigning(unittest.TestCase):
    def test_signed_get_signs_the_query_string_it_sends(self):
        from urllib.parse import parse_qs, urlparse

        from futures_bot.exchange.client import MexcFuturesClient

        client = MexcFuturesClient(
            api_key="test-key", api_secret="test-secret",
            base_url="https://example.test", rate_limit_per_sec=100,
        )
        captured: dict = {}

        class Response:
            status_code = 200
            text = '{"success":true,"code":0,"data":[]}'

            def json(self):
                return {"success": True, "code": 0, "data": []}

        class Session:
            def request(self, method, url, **kwargs):
                captured["method"] = method
                captured["url"] = url
                captured["headers"] = kwargs.get("headers") or {}
                return Response()

        client.session = Session()
        client.get_leverage("BTC_USDT")

        parsed = urlparse(captured["url"])
        self.assertEqual(parsed.query, "symbol=BTC_USDT")
        self.assertEqual(parse_qs(parsed.query), {"symbol": ["BTC_USDT"]})
        signature = client._sign(
            captured["headers"]["Request-Time"], "symbol=BTC_USDT"
        )
        self.assertEqual(captured["headers"]["Signature"], signature)

    def test_signed_get_without_params_signs_empty_string(self):
        from futures_bot.exchange.client import MexcFuturesClient

        client = MexcFuturesClient(
            api_key="test-key", api_secret="test-secret",
            base_url="https://example.test", rate_limit_per_sec=100,
        )
        captured: dict = {}

        class Response:
            status_code = 200
            text = '{"success":true,"code":0,"data":{"positionMode":1}}'

            def json(self):
                return {"success": True, "code": 0, "data": {"positionMode": 1}}

        class Session:
            def request(self, method, url, **kwargs):
                captured["url"] = url
                captured["headers"] = kwargs.get("headers") or {}
                return Response()

        client.session = Session()
        client.position_mode()

        self.assertNotIn("?", captured["url"])
        signature = client._sign(captured["headers"]["Request-Time"], "")
        self.assertEqual(captured["headers"]["Signature"], signature)

    def test_rate_limited_market_request_retries_then_succeeds(self):
        from unittest.mock import patch

        from futures_bot.exchange.client import MexcFuturesClient

        client = MexcFuturesClient(
            base_url="https://example.test", rate_limit_per_sec=100, max_retries=2,
        )
        calls = {"n": 0}

        class Response:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload
                import json as _json
                self.text = _json.dumps(payload)

            def json(self):
                return self._payload

        class Session:
            def request(self, method, url, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    return Response({
                        "success": False, "code": 510,
                        "message": "Endpoint rate limit exceeded",
                    })
                return Response({
                    "success": True, "code": 0,
                    "data": [{"symbol": "BTC_USDT"}],
                })

        client.session = Session()
        with patch("futures_bot.exchange.client.time.sleep"):
            rows = client.tickers()
        self.assertEqual(calls["n"], 2)
        self.assertEqual(rows[0]["symbol"], "BTC_USDT")


class TestPreflight(unittest.TestCase):
    def test_read_only_checks_pass_with_fake_client(self):
        cfg = make_config()
        client = FakeHttpClient()
        report = Preflight(cfg, client=client).run(live=False)
        self.assertTrue(report.ok, report.summary())
        names = {c.name for c in report.checks}
        self.assertIn("public connectivity", names)
        self.assertIn("signed account read", names)
        self.assertIn("contract metadata", names)

    def test_missing_credentials_block_live(self):
        cfg = make_config()
        client = FakeHttpClient()
        client.has_credentials = False
        report = Preflight(cfg, client=client).run(live=True)
        self.assertFalse(report.ok)


class TestMarketHistory(unittest.TestCase):
    def test_history_pages_back_with_millisecond_candle_timestamps(self):
        # Reproduces the unit bug where candle ts (ms) was compared with the
        # pagination cursor (s), which stopped after the first 1500-bar page.
        now = int(time.time())
        step = 300
        bars = [now - k * step for k in range(5000)][::-1]

        class FakeKlines:
            def klines(self, symbol, interval="Min5", limit=1500, start=None, end=None):
                picked = [t for t in bars if start <= t <= end][-limit:]
                return [
                    Candle(ts=t * 1000, open=1.0, high=1.0, low=1.0, close=1.0,
                           volume=1.0, amount=1.0)
                    for t in picked
                ]

        market = MarketData(FakeKlines(), make_config())
        out = market.history("TINY_USDT", "Min5", days=15)
        self.assertGreater(len(out), 4000)  # ~4320 bars, not one 1500-bar page
        self.assertEqual(len({c.ts for c in out}), len(out))
        self.assertLess(out[0].ts, out[-1].ts)


def _state(contract: Contract, price: float = 60000.0):
    from futures_bot.models import FundingInfo, MarketState, NewsView

    ticker = Ticker(
        symbol=contract.symbol, last=price, bid=price * 0.9999,
        ask=price * 1.0001, volume24=1, amount24=10_000_000,
        hold_vol=100, high24=price * 1.01, low24=price * 0.99,
        rise_fall_rate=0.01, funding_rate=0.0001, index_price=price,
        fair_price=price, ts=now_ms(),
    )
    candle = Candle(ts=now_ms(), open=price, high=price, low=price,
                    close=price, volume=1)
    return MarketState(
        symbol=contract.symbol, contract=contract, ticker=ticker,
        candles={"Min5": [candle] * 150}, primary_interval="Min5", ind={},
        regime="trend", regime_strength=0.5, structure={}, patterns=[],
        orderbook=None,
        funding=FundingInfo(
            symbol=contract.symbol, rate=0.0001, max_rate=0.0018,
            min_rate=-0.0018, collect_cycle=8, next_settle_time=now_ms() + 3_600_000,
            index_price=price, fair_price=price, ts=now_ms(),
        ),
        oi_change_pct=0.0, news=NewsView(), ts=now_ms(),
        extra={"htf_trend": 0.2},
    )


class TestSignalAccuracy(unittest.TestCase):
    def _trend_candles(self, n: int = 160, start: float = 100.0, step: float = 0.25):
        out = []
        base_ts = now_ms() - (n + 5) * 300_000
        price = start
        for i in range(n):
            o = price
            c = price + step
            h = max(o, c) + abs(step) * 0.4
            l = min(o, c) - abs(step) * 0.4
            out.append(Candle(ts=base_ts + i * 300_000, open=o, high=h, low=l,
                              close=c, volume=1000.0 + (i % 5) * 100.0))
            price = c
        return out

    def test_structure_dedupe_and_invalidated_sweep(self):
        from futures_bot.analysis.structure import _dedupe, _sweep, analyze

        self.assertEqual(_dedupe([(1, 10.0), (2, 12.0)], keep_high=True), [(2, 12.0)])
        self.assertEqual(_dedupe([(1, 10.0), (2, 8.0)], keep_high=False), [(2, 8.0)])

        candles = self._trend_candles(40, start=100.0, step=-0.2)
        lows = [(10, 96.0)]
        # Bar -5 swept 96 and closed above, then bar -1 closed below 96 -> invalidated
        candles[-5] = Candle(ts=candles[-5].ts, open=96.5, high=97.0, low=95.5, close=96.2, volume=1200)
        candles[-1] = Candle(ts=candles[-1].ts, open=96.1, high=96.2, low=95.0, close=95.1, volume=1500)
        self.assertEqual(_sweep(candles, [], lows, lookback=6), "")

        # Bullish BOS/MSS off most recent swing in a downtrend (not blocked by early ATH)
        wave_closes = [
            150, 148, 145, 142, 140, 138, 135, 132, 134, 136,
            133, 129, 125, 122, 118, 115, 117, 119, 116, 112,
            108, 105, 102, 100, 103, 106, 102, 98, 95, 93,
            96, 99, 95, 91, 89, 92, 95, 98, 101, 103,
        ]
        base_ts = now_ms() - 50 * 300_000
        wave = [
            Candle(ts=base_ts + idx * 300_000, open=p - 0.5, high=p + 0.5, low=p - 1.0, close=float(p), volume=1000.0)
            for idx, p in enumerate(wave_closes)
        ]
        st = analyze(wave)
        self.assertEqual(st.trend, "bearish")
        self.assertEqual(st.bos, "bullish")
        self.assertEqual(st.mss, "bullish")

    def test_closed_bars_drops_forming_candle_only(self):
        from futures_bot.analysis.context import ContextBuilder

        closed = self._trend_candles(130)
        forming = Candle(ts=now_ms() - 30_000, open=130.0, high=131.0, low=129.0, close=130.5, volume=10)
        trimmed = ContextBuilder._closed_bars(closed + [forming], "Min5", 120)
        self.assertEqual(len(trimmed), 130)
        untouched = ContextBuilder._closed_bars(closed, "Min5", 120)
        self.assertEqual(len(untouched), 130)

    def test_extreme_fear_does_not_freeze_regime_and_sentiment_respects_downtrend(self):
        from futures_bot.agents.sentiment import SentimentAgent
        from futures_bot.analysis import indicators, regime as regime_mod
        from futures_bot.analysis.structure import analyze
        from futures_bot.models import MacroView, NewsView

        candles = self._trend_candles(160, start=150.0, step=-0.3)
        ind = indicators.compute(candles)
        st = analyze(candles, ind=ind)
        reg = regime_mod.detect(candles, st, spread_bps=2.0, atr_pct=0.5, news_risk=0.0, fear_greed=8, ind=ind)
        self.assertNotEqual(reg.risk_state, "risk_off")

        state = _state(btc_contract(), price=candles[-1].close)
        state.news = NewsView(macro_view=MacroView(fear_greed=8, ts=now_ms()))
        state.extra["regime"] = reg
        rep = SentimentAgent(make_config()).analyze(state)
        self.assertLessEqual(rep.bias, 0.0)

    def test_technical_agent_uncompressed_and_selector_penalizes_opposing_ensemble(self):
        from futures_bot.agents.central import CentralDecisionEngine, Ensemble
        from futures_bot.agents.technical import TechnicalAgent
        from futures_bot.analysis import indicators
        from futures_bot.analysis.structure import analyze
        from futures_bot.strategies import LiquiditySweep, StrategySelector

        cfg = make_config()
        candles = self._trend_candles(180, start=100.0, step=0.35)
        ind = indicators.compute(candles)
        st = analyze(candles, ind=ind)
        state = _state(btc_contract(), price=candles[-1].close)
        state.candles = {"Min5": candles}
        state.ind = ind
        state.extra.update({
            "structure": st,
            "htf_trend": 0.7,
            "fast_trend": 0.5,
            "ind_snapshot": indicators.snapshot(ind),
        })
        tech = TechnicalAgent(cfg).analyze(state)
        self.assertGreater(tech.bias, 0.50)

        # Opposing strong ensemble must veto or reduce score, never boost it
        bear_candles = self._trend_candles(180, start=200.0, step=-0.35)
        bear_ind = indicators.compute(bear_candles)
        bear_st = analyze(bear_candles, ind=bear_ind)
        bear_st.sweep = "bullish"
        bear_state = _state(btc_contract(), price=bear_candles[-1].close)
        bear_state.candles = {"Min5": bear_candles}
        bear_state.ind = bear_ind
        bear_state.extra.update({
            "structure": bear_st,
            "htf_trend": -0.6,
            "fast_trend": -0.4,
            "ind_snapshot": indicators.snapshot(bear_ind),
        })
        self.assertIsNone(LiquiditySweep(cfg).evaluate(bear_state))

        selector = StrategySelector(cfg)
        opp_ensemble = Ensemble(bias=-0.45, confidence=0.70, side="SHORT", score=0.315)
        sel = selector.select(state, opp_ensemble)
        self.assertIsNone(sel.signal)

        # Central engine keeps score consistent with regime-damped bias
        ens = CentralDecisionEngine(cfg).assess(state)
        self.assertAlmostEqual(ens.score, abs(ens.bias) * ens.confidence, places=5)

    def test_risk_rejects_excessive_cost_relative_to_one_r(self):
        cfg = make_config(strategy__min_stop_pct=0.05)
        risk = RiskManager(cfg)
        contract = btc_contract(
            symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1,
            max_leverage=50, taker_fee=0.0005, mmr=0.005,
        )
        state = _state(contract, price=1.0)
        # 0.10% stop with 0.16% round-trip cost (fees+slippage) exceeds 50% of 1R
        sizing = risk.plan(state, "LONG", equity=10.0, available=10.0, stop_pct=0.10)
        self.assertFalse(sizing.ok)
        self.assertIn("round-trip costs", sizing.reason)

    def test_efficiency_ratio_distinguishes_trend_from_chop(self):
        from futures_bot.analysis.indicators import efficiency_ratio

        smooth = [100.0 + i * 0.5 for i in range(40)]
        choppy = [100.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(40)]
        er_smooth = efficiency_ratio(smooth, 20)[-1]
        er_chop = efficiency_ratio(choppy, 20)[-1]
        self.assertGreater(er_smooth, 0.9)
        self.assertLess(er_chop, 0.15)

    def test_backtest_gate_blocks_losing_and_approves_profitable_setups(self):
        import math
        import random
        from futures_bot.backtest import BacktestGate, BacktestResult

        cfg = make_config()
        gate = BacktestGate(cfg)
        contract = btc_contract(
            symbol="TINY_USDT", base="TINY", contract_size=1.0, min_vol=1,
            max_leverage=50, price_unit=0.0001, price_scale=4,
        )
        state = _state(contract, price=1.0)

        # Seed cache directly to verify symbol, strategy, and side gate logic deterministically
        good = BacktestResult(
            symbol="TINY_USDT", bars=1200, trades=8, win_rate=75.0,
            profit_factor=2.5, net_pnl=15.0,
            strategy_stats={
                "trend_pullback": {"trades": 5, "wins": 4, "net_pnl": 12.0},
                "liquidity_sweep": {"trades": 3, "wins": 1, "net_pnl": -2.0},
            },
            side_stats={
                "LONG": {"trades": 5, "wins": 4, "net_pnl": 14.0},
                "SHORT": {"trades": 3, "wins": 1, "net_pnl": -1.0},
            },
        )
        gate._cache[("TINY_USDT", "Min5")] = (time.time(), good)

        ok_res = gate.verify(state, "trend_pullback", "LONG")
        self.assertTrue(ok_res.ok, ok_res.reason)
        self.assertTrue(ok_res.cached)

        bad_strat = gate.verify(state, "liquidity_sweep", "LONG")
        self.assertFalse(bad_strat.ok)
        self.assertIn("liquidity_sweep", bad_strat.reason)

        bad_side = gate.verify(state, "trend_pullback", "SHORT")
        self.assertFalse(bad_side.ok)
        self.assertIn("SHORT", bad_side.reason)

        # Real simulation on a profitable trending series passes end-to-end
        gate2 = BacktestGate(cfg)
        rng = random.Random(101)
        base_ts = now_ms() - 600 * 300_000
        candles = []
        p = 1.0
        for i in range(600):
            drift = 0.0016 + 0.001 * math.sin(i / 25)
            o = p
            cl = max(0.2, o * (1 + drift + rng.gauss(0, 0.0028)))
            h = max(o, cl) * (1 + abs(rng.gauss(0, 0.0015)))
            l = min(o, cl) * (1 - abs(rng.gauss(0, 0.0015)))
            v = 1000.0 * (1 + abs(cl / o - 1) * 100)
            candles.append(Candle(ts=base_ts + i * 300_000, open=o, high=h, low=l, close=cl, volume=v, amount=v * cl))
            p = cl
        live_ok = gate2.verify(state, "momentum_breakout", "LONG", candles=candles)
        self.assertTrue(live_ok.ok, live_ok.reason)
        self.assertGreaterEqual(live_ok.win_rate, 60.0)


if __name__ == "__main__":
    unittest.main()
