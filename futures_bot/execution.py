"""Order execution: historical backtest simulator and hardened live MEXC broker.

Live rules
----------
* every order carries a unique ``externalOid`` (idempotency key);
* a failed order POST is never blindly retried - the broker looks the order up
  by that key before deciding anything;
* an order is only reported as a fill after ``state == completed`` (3) and a
  non-zero ``dealVol``;
* partial fills are accepted and the remainder is cancelled;
* closing uses the exchange position id when available and treats a
  "position does not exist" error as ``PositionGone``;
* reconciliation compares the local book with ``open_positions`` and the
  USDT balance and reports every difference.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional

from .exchange.client import MexcFuturesClient, MexcFuturesError
from .exchange.market import MarketData
from .models import Account, Contract, Fill, Position, Ticker, now_ms
from .portfolio import Portfolio

log = logging.getLogger("futures.execution")

CLOSE_LONG = 4
CLOSE_SHORT = 2
OPEN_LONG = 1
OPEN_SHORT = 3

ORDER_COMPLETED = 3
ORDER_CANCELLED = 4
ORDER_INVALID = 5

_FATAL_ORDER_CODES = {401, 402, 406, 513, 602, 701, 702, 703, 704, 1000, 1001, 1002, 6005}
_NOT_FOUND_CODES = {2007, 2009, 2040}


class BrokerError(RuntimeError):
    pass


class PositionGone(BrokerError):
    """The exchange holds no position to close."""


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# backtest simulator (never used by the live engine)
# ---------------------------------------------------------------------------
class BacktestBroker:
    """Simulated fills for the historical backtester only."""

    simulated = True

    def __init__(self, config):
        self.cfg = config
        self.fee_pct = float(config.get("backtest.fee_pct", 0.02)) / 100.0
        self.slippage = float(config.get("backtest.slippage_bps", 3)) / 10000.0

    def _slip(self, price: float, buying: bool) -> float:
        return price * (1.0 + self.slippage) if buying else price * (1.0 - self.slippage)

    def _fee(self, notional: float, contract: Contract | None = None) -> float:
        rate = contract.taker_fee if contract and contract.taker_fee > 0 else self.fee_pct
        return abs(notional) * rate

    def open_position(
        self, symbol: str, side: str, vol: float, price: float,
        contract: Contract, leverage: int, ts: int | None = None, **_: Any,
    ) -> Fill:
        buying = side.upper() == "LONG"
        fill_price = self._slip(price, buying)
        notional = vol * contract.contract_size * fill_price
        return Fill(
            symbol=symbol, action=f"OPEN_{side.upper()}", vol=vol, price=fill_price,
            fee=self._fee(notional, contract), ts=ts or now_ms(), simulated=True,
            order_id=f"bt-{uuid.uuid4().hex[:10]}", deal_vol=vol,
        )

    def close_position(
        self, symbol: str, side: str, vol: float, price: float,
        contract: Contract, position_id: int = 0, ts: int | None = None, **_: Any,
    ) -> Fill:
        # closing a long sells, closing a short buys
        selling = side.upper() == "LONG"
        fill_price = self._slip(price, not selling)
        notional = vol * contract.contract_size * fill_price
        return Fill(
            symbol=symbol, action=f"CLOSE_{side.upper()}", vol=vol, price=fill_price,
            fee=self._fee(notional, contract), ts=ts or now_ms(), simulated=True,
            order_id=f"bt-{uuid.uuid4().hex[:10]}", deal_vol=vol,
        )

    def reconcile(self, portfolio: Portfolio) -> dict[str, Any]:
        return {"removed": [], "adjusted": {}, "extra": {}, "imported": [], "gone": [], "account": None}

    def flatten(self, portfolio: Portfolio, market: MarketData) -> list:
        fills = []
        for symbol, pos in list(portfolio.positions.items()):
            contract = market.contract(symbol)
            ticker = market.ticker(symbol)
            if contract is None or ticker is None:
                continue
            fill = self.close_position(symbol, pos.side, pos.vol, ticker.last, contract)
            portfolio.reduce_position(symbol, pos.vol, fill, "flatten")
            fills.append(fill)
        return fills

    def transfer_flows(self, since_ms: int = 0) -> float:
        return 0.0

    def external_close_orders(self, pos: Position, known_oids=None) -> list[dict[str, Any]]:
        return []


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------
class LiveBroker:
    simulated = False

    def __init__(self, client: MexcFuturesClient, market: MarketData, config):
        self.client = client
        self.market = market
        self.cfg = config
        self.fill_timeout = float(config.get("exchange.fill_timeout_sec", 12))
        self.order_type = str(config.get("exchange.order_type", "ioc")).lower()
        self.slippage_bps = float(config.get("risk.slippage_bps", 3))
        self.exit_slippage_bps = max(
            self.slippage_bps, float(config.get("exchange.exit_slippage_bps", 100))
        )
        self.exit_retry_slippage_bps = max(
            self.exit_slippage_bps, float(config.get("exchange.exit_retry_slippage_bps", 300))
        )
        self.manage_mode = bool(config.get("exchange.manage_position_mode", True))
        self.open_type = 2 if str(config.get("risk.margin_mode", "isolated")).lower() == "cross" else 1
        self.attach_stop = bool(config.get("exchange.attach_stop_loss", False))
        self.disaster_mult = max(1.1, float(config.get("exchange.disaster_stop_mult", 1.8)))
        self.position_mode: Optional[int] = None
        self._leverage_cache: dict[tuple[str, str], int] = {}
        self.quote = str(config.get("exchange.quote_asset", "USDT"))

    # -------------------------------------------------------------- account
    def account(self) -> Account:
        row = self.client.asset(self.quote)
        if not row:
            raise BrokerError("MEXC returned no USDT futures account")
        return Account(
            equity=_f(row.get("equity")),
            available=_f(row.get("availableBalance")),
            position_margin=_f(row.get("positionMargin")),
            frozen=_f(row.get("frozenBalance")),
            unrealized=_f(row.get("unrealized")),
            currency=self.quote,
            ts=now_ms(),
        )

    def free_margin(self) -> float:
        return self.account().available

    def free_quote(self) -> float:
        return self.free_margin()

    def exchange_positions(self) -> list[dict[str, Any]]:
        return self.client.open_positions()

    def exchange_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if symbol:
            return self.client.open_orders(symbol)
        out: list[dict[str, Any]] = []
        for contract in self.market.eligible_contracts().values():
            try:
                out.extend(self.client.open_orders(contract.symbol))
            except MexcFuturesError:
                continue
        return out

    # ------------------------------------------------------------- prepare
    def prepare(self, contract: Contract, side: str, leverage: int) -> None:
        self._ensure_position_mode()
        self._ensure_leverage(contract, side, leverage)

    def _ensure_position_mode(self) -> None:
        if self.position_mode is None:
            try:
                self.position_mode = int(self.client.position_mode())
            except MexcFuturesError as exc:
                log.warning("position mode unavailable: %s", exc)
                self.position_mode = 1
        desired = 1 if str(self.cfg.get("exchange.position_mode", "hedge")) == "hedge" else 2
        if self.position_mode == desired or not self.manage_mode:
            return
        try:
            self.client.set_position_mode(desired)
            self.position_mode = desired
            log.warning("switched MEXC futures position mode to %s", desired)
        except MexcFuturesError as exc:
            log.warning(
                "could not switch position mode to %s (%s); continuing with mode %s",
                desired, exc, self.position_mode,
            )

    def _ensure_leverage(self, contract: Contract, side: str, leverage: int) -> None:
        key = (contract.symbol, side.upper())
        if self._leverage_cache.get(key) == leverage:
            return
        position_type = 1 if side.upper() == "LONG" else 2
        try:
            self.client.change_leverage(
                contract.symbol, leverage, position_type=position_type,
                open_type=self.open_type,
            )
        except MexcFuturesError as first:
            # existing position: the API then wants positionId instead
            try:
                rows = self.client.open_positions(contract.symbol)
            except MexcFuturesError:
                rows = []
            match = next(
                (r for r in rows if _i(r.get("positionType")) == position_type and _f(r.get("holdVol")) > 0),
                None,
            )
            if not match:
                raise BrokerError(f"could not set {leverage}x leverage on {contract.symbol}: {first}")
            try:
                self.client.change_leverage(
                    contract.symbol, leverage,
                    position_id=_i(match.get("positionId")), open_type=self.open_type,
                )
            except MexcFuturesError as second:
                raise BrokerError(f"could not set {leverage}x leverage on {contract.symbol}: {second}")
        self._leverage_cache[key] = leverage

    # ---------------------------------------------------------------- fills
    def open_position(
        self, symbol: str, side: str, vol: float, price: float,
        contract: Contract, leverage: int, stop_price: float = 0.0, **_: Any,
    ) -> Fill:
        side = side.upper()
        vol = contract.round_volume(vol, "down")
        if vol < contract.min_vol:
            raise BrokerError(f"{symbol}: volume {vol:g} below minimum {contract.min_vol:g}")
        self.prepare(contract, side, leverage)
        ticker = self.market.ticker(symbol)
        order_side = OPEN_LONG if side == "LONG" else OPEN_SHORT
        buy = side == "LONG"
        order_price, order_type = self._order_price(buy, ticker, price, contract)
        external_oid = self._new_oid()
        payload = {
            "symbol": contract.symbol,
            "price": order_price,
            "vol": vol,
            "leverage": int(leverage),
            "side": order_side,
            "type": order_type,
            "openType": self.open_type,
            "positionMode": self.position_mode or 1,
            "externalOid": external_oid,
        }
        if self.attach_stop and stop_price > 0:
            # disaster stop only: wider than the managed stop so the in-process
            # trailing logic stays in charge, but a crash still leaves protection.
            distance = abs(order_price - stop_price)
            if distance > 0:
                raw = (
                    order_price - distance * self.disaster_mult if side == "LONG"
                    else order_price + distance * self.disaster_mult
                )
                payload["stopLossPrice"] = contract.round_price(
                    raw, "down" if side == "LONG" else "up"
                )
        if self.position_mode == 2:
            payload["reduceOnly"] = False
        order = self._submit(payload, contract.symbol, side, external_oid)
        return self._fill_from_order(order, contract, side, opening=True)

    def close_position(
        self, symbol: str, side: str, vol: float, price: float,
        contract: Contract, position_id: int = 0, **_: Any,
    ) -> Fill:
        side = side.upper()
        vol = contract.round_volume(vol, "down")
        if vol <= 0:
            raise BrokerError(f"{symbol}: nothing left to close")
        ticker = self.market.ticker(symbol)
        order_side = CLOSE_LONG if side == "LONG" else CLOSE_SHORT
        buy = side == "SHORT"       # closing a short buys
        order_price, order_type = self._order_price(
            buy, ticker, price, contract, self.exit_slippage_bps,
        )
        external_oid = self._new_oid()
        payload: dict[str, Any] = {
            "symbol": contract.symbol,
            "price": order_price,
            "vol": vol,
            "side": order_side,
            "type": order_type,
            "openType": self.open_type,
            "externalOid": external_oid,
        }
        if position_id:
            payload["positionId"] = int(position_id)
        if self.position_mode == 2:
            payload["reduceOnly"] = True
        try:
            order = self._submit(payload, contract.symbol, side, external_oid)
        except BrokerError as exc:
            text = str(exc).lower()
            if any(word in text for word in ("position does not exist", "position not exist", "no position", "position insufficient")):
                raise PositionGone(str(exc)) from exc
            if "code 18" not in text:
                raise
            # MEXC errorCode 18 = IOC_CANCEL with zero filled volume.  Because
            # _await_order only raises this when dealVol <= 0, resubmitting once
            # cannot duplicate a fill; widen the collar so the stop exits now.
            log.warning(
                "%s: exit IOC cancelled with zero fill; retrying with %.0f bps collar",
                contract.symbol, self.exit_retry_slippage_bps,
            )
            ticker = self.market.ticker(symbol)
            order_price, order_type = self._order_price(
                buy, ticker, price, contract, self.exit_retry_slippage_bps,
            )
            external_oid = self._new_oid()
            payload["price"] = order_price
            payload["type"] = order_type
            payload["externalOid"] = external_oid
            try:
                order = self._submit(payload, contract.symbol, side, external_oid)
            except BrokerError as retry_exc:
                retry_text = str(retry_exc).lower()
                if any(word in retry_text for word in ("position does not exist", "position not exist", "no position", "position insufficient")):
                    raise PositionGone(str(retry_exc)) from retry_exc
                raise
        return self._fill_from_order(order, contract, side, opening=False)

    def _order_price(
        self, buy: bool, ticker: Ticker | None, price: float,
        contract: Contract, slippage_bps: float | None = None,
    ) -> tuple[float, int]:
        if self.order_type == "market":
            return 0.0, 5
        ref = price
        if ticker is not None:
            if buy and ticker.ask > 0:
                ref = ticker.ask
            elif not buy and ticker.bid > 0:
                ref = ticker.bid
        bps = self.slippage_bps if slippage_bps is None else float(slippage_bps)
        slip = bps / 10_000.0 + 0.0005
        raw = ref * (1.0 + slip) if buy else ref * (1.0 - slip)
        rounded = contract.round_price(raw, "up" if buy else "down")
        return max(rounded, contract.price_unit or 10 ** -contract.price_scale), 3

    def _submit(
        self, payload: dict[str, Any], symbol: str, side: str, external_oid: str,
    ) -> dict[str, Any]:
        try:
            order_id = self.client.place_order(payload)
            log.info("order submitted %s %s oid=%s id=%s", side, symbol, external_oid, order_id)
        except MexcFuturesError as exc:
            if exc.ambiguous:
                log.warning(
                    "order outcome unknown for %s %s (oid=%s) - looking it up, not resubmitting",
                    side, symbol, external_oid,
                )
                existing = self._find_order(symbol, external_oid, attempts=6, delay=1.0)
                if existing is None:
                    raise BrokerError(
                        f"order outcome unknown and not found by id {external_oid}; "
                        "check the MEXC order list before retrying"
                    ) from exc
                return self._await_order(symbol, external_oid, existing)
            raise BrokerError(str(exc)) from exc
        return self._await_order(symbol, external_oid)

    def _await_order(
        self, symbol: str, external_oid: str,
        known: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self.fill_timeout
        order = known
        last_error = ""
        while time.monotonic() < deadline:
            if order is None:
                order = self._find_order(symbol, external_oid, attempts=1)
            if order:
                state = _i(order.get("state"))
                dealt = _f(order.get("dealVol"))
                if state == ORDER_COMPLETED:
                    if dealt <= 0:
                        raise BrokerError(f"order {external_oid} completed with zero volume")
                    return order
                if state in {ORDER_CANCELLED, ORDER_INVALID}:
                    if dealt > 0:
                        log.warning("order %s %s ended partial: %.8f filled", symbol, external_oid, dealt)
                        return order
                    msg = order.get("errorCode") or state
                    raise BrokerError(f"order {external_oid} rejected/cancelled (code {msg})")
            time.sleep(0.5)
            order = None

        # timed out: cancel the remainder and accept whatever filled
        log.warning("order %s %s not final after %.0fs - cancelling", symbol, external_oid, self.fill_timeout)
        order = self._find_order(symbol, external_oid, attempts=2, delay=0.2)
        if order:
            order_id = order.get("orderId")
            if order_id:
                try:
                    self.client.cancel_orders([order_id])
                except MexcFuturesError as exc:
                    last_error = str(exc)
                    log.warning("cancel failed for %s: %s", order_id, exc)
            order = self._find_order(symbol, external_oid, attempts=3, delay=0.3) or order
            if _f(order.get("dealVol")) > 0:
                return order
        raise BrokerError(f"order {external_oid} did not fill before timeout {last_error}".strip())

    def _find_order(
        self, symbol: str, external_oid: str, attempts: int = 1, delay: float = 0.5,
    ) -> dict[str, Any] | None:
        for attempt in range(max(1, attempts)):
            try:
                order = self.client.order_by_external(symbol, external_oid)
                if order:
                    return order
            except MexcFuturesError as exc:
                if exc.code in _FATAL_ORDER_CODES:
                    raise BrokerError(str(exc)) from exc
                if exc.code not in _NOT_FOUND_CODES:
                    log.debug("order lookup %s: %s", external_oid, exc)
            if attempt + 1 < attempts:
                time.sleep(delay)
        return None

    def _fill_from_order(
        self, order: dict[str, Any], contract: Contract, side: str, opening: bool,
    ) -> Fill:
        dealt = _f(order.get("dealVol"))
        avg = _f(order.get("dealAvgPrice")) or _f(order.get("price"))
        fee = _f(order.get("takerFee")) + _f(order.get("makerFee"))
        action = f"{'OPEN' if opening else 'CLOSE'}_{side.upper()}"
        if dealt <= 0:
            raise BrokerError(f"order {order.get('externalOid','')} reports no filled volume")
        if avg <= 0:
            raise BrokerError(f"order {order.get('externalOid','')} reports no average price")
        return Fill(
            symbol=contract.symbol,
            action=action,
            vol=dealt,
            price=avg,
            fee=fee,
            ts=now_ms(),
            order_id=str(order.get("orderId", "")),
            external_oid=str(order.get("externalOid", "")),
            deal_vol=dealt,
            simulated=False,
            raw=order,
        )

    @staticmethod
    def _new_oid() -> str:
        # MEXC externalOid max length is 32
        return "fb" + uuid.uuid4().hex[:30]

    # ---------------------------------------------------------- reconcile
    def reconcile(self, portfolio: Portfolio) -> dict[str, Any]:
        report: dict[str, Any] = {
            "removed": [], "adjusted": {}, "extra": {}, "imported": [],
            "gone": [], "account": None, "warnings": [], "exchange_positions": {},
        }
        account = self.account()
        report["account"] = account
        try:
            rows = self.client.open_positions()
        except MexcFuturesError as exc:
            raise BrokerError(f"could not read open positions: {exc}") from exc

        by_symbol: dict[str, dict[str, Any]] = {}
        for row in rows:
            symbol = str(row.get("symbol", "")).upper()
            vol = _f(row.get("holdVol"))
            if not symbol or vol <= 0:
                continue
            existing = by_symbol.get(symbol)
            if existing is None or vol > _f(existing.get("holdVol")):
                by_symbol[symbol] = row
            else:
                report["warnings"].append(f"{symbol}: multiple exchange positions, tracking the largest")
        report["exchange_positions"] = by_symbol

        marks: dict[str, float] = {}
        for symbol, row in by_symbol.items():
            contract = self.market.contract(symbol)
            ticker = self.market.ticker(symbol)
            if contract is None or ticker is None:
                report["warnings"].append(f"{symbol}: no market data for exchange position")
                continue
            marks[symbol] = ticker.last
            local = portfolio.positions.get(symbol)
            exch_side = "LONG" if _i(row.get("positionType")) == 1 else "SHORT"
            exch_vol = _f(row.get("holdVol"))
            entry = _f(row.get("holdAvgPrice")) or ticker.last
            if local is None:
                pos = Position(
                    symbol=symbol, side=exch_side, vol=exch_vol, entry_price=entry,
                    leverage=_i(row.get("leverage"), 1),
                    margin=_f(row.get("im")),
                    stop=0.0, take_profit=0.0, opened_ts=now_ms(),
                    initial_stop=0.0, initial_vol=exch_vol,
                    peak_price=entry, trough_price=entry,
                    liquidation_price=_f(row.get("liquidatePrice")),
                    position_id=_i(row.get("positionId")),
                    strategy="exchange-import", mode="live",
                )
                pos.set_contract_size(contract.contract_size)
                max_stop = float(self.cfg.get("strategy.max_stop_pct", 1.3)) / 100.0
                if exch_side == "LONG":
                    pos.stop = entry * (1.0 - max_stop)
                    pos.take_profit = entry * (1.0 + max_stop * float(self.cfg.get("strategy.take_profit_r", 1.7)))
                else:
                    pos.stop = entry * (1.0 + max_stop)
                    pos.take_profit = entry * (1.0 - max_stop * float(self.cfg.get("strategy.take_profit_r", 1.7)))
                pos.initial_stop = pos.stop
                pos._atr = 0.0
                portfolio.positions[symbol] = pos
                report["imported"].append(symbol)
                log.warning("%s: imported untracked exchange position (%s %.8f)", symbol, exch_side, exch_vol)
                continue

            if local.side != exch_side:
                report["warnings"].append(
                    f"{symbol}: local {local.side} != exchange {exch_side}; adopting exchange"
                )
                portfolio.positions.pop(symbol, None)
                continue
            if abs(local.vol - exch_vol) > max(1e-12, exch_vol * 1e-6):
                report["adjusted"][symbol] = (local.vol, exch_vol)
                local.vol = exch_vol
            local.entry_price = entry or local.entry_price
            local.margin = _f(row.get("im")) or local.margin
            local.leverage = _i(row.get("leverage"), local.leverage)
            local.liquidation_price = _f(row.get("liquidatePrice")) or local.liquidation_price
            local.position_id = _i(row.get("positionId"), local.position_id)

        for symbol, pos in list(portfolio.positions.items()):
            if symbol in by_symbol:
                continue
            ticker = self.market.ticker(symbol)
            mark = ticker.last if ticker else pos.entry_price
            report["gone"].append((symbol, mark))
            # do not silently delete: the engine settles the PnL at the mark
            report["removed"].append(symbol)

        # exchange balances other than USDT are reported, never touched
        try:
            for row in self.client.assets():
                currency = str(row.get("currency", "")).upper()
                if currency and currency != self.quote and abs(_f(row.get("equity"))) > 0:
                    report["extra"][currency] = _f(row.get("equity"))
        except MexcFuturesError:
            pass

        # align wallet balance with exchange equity
        unreal = portfolio.unrealized(marks)
        portfolio.balance = account.equity - unreal
        portfolio.free_margin_override = account.available
        portfolio.updated_ts = now_ms()
        return report

    def transfer_flows(self, since_ms: int = 0) -> float:
        """Net capital moved out of the futures wallet since *since_ms*.

        Positive = net withdrawals (OUT), negative = net deposits (IN).
        Only settled transfers count.  Returns 0.0 if history is unavailable.
        """
        total = 0.0
        try:
            rows = self.client.transfer_records(page=1, page_size=100)
        except MexcFuturesError as exc:
            log.debug("transfer history unavailable: %s", exc)
            return 0.0
        for row in rows:
            try:
                ts = int(row.get("createTime") or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts < since_ms:
                continue
            if str(row.get("state", "")).upper() != "SUCCESS":
                continue
            amount = abs(_f(row.get("amount")))
            kind = str(row.get("type", "")).upper()
            if kind == "OUT":
                total += amount
            elif kind == "IN":
                total -= amount
        return total

    def external_close_orders(self, pos: Position, known_oids=None) -> list[dict[str, Any]]:
        """Filled closing orders on the exchange that the bot did not submit.

        Used when a position vanishes from the exchange because it was closed
        manually (or by an exchange-side trigger) while the engine was running.
        """
        known = {str(o) for o in (known_oids or ()) if o}
        close_side = 4 if pos.side == "LONG" else 2  # 4=close long, 2=close short
        try:
            rows = self.client.history_orders(page=1, page_size=100)
        except MexcFuturesError as exc:
            log.debug("order history unavailable: %s", exc)
            return []
        found: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("symbol", "")).upper() != pos.symbol.upper():
                continue
            if _i(row.get("side")) != close_side:
                continue
            if _i(row.get("state")) != 3:  # fully filled only
                continue
            if _f(row.get("dealVol")) <= 0 or _f(row.get("dealAvgPrice")) <= 0:
                continue
            ts = int(row.get("createTime") or 0)
            if ts and ts < (pos.opened_ts or 0) - 5_000:
                continue
            pid = _i(row.get("positionId"), 0)
            if pos.position_id and pid and pid != pos.position_id:
                continue
            oid = str(row.get("externalOid") or "")
            if oid and oid in known:
                continue
            found.append(row)
        found.sort(key=lambda r: int(r.get("createTime") or 0))
        return found

    # ------------------------------------------------------------ flatten
    def flatten(self, portfolio: Portfolio, market: MarketData) -> list:
        fills = []
        for symbol, pos in list(portfolio.positions.items()):
            contract = market.contract(symbol)
            ticker = market.ticker(symbol)
            if contract is None or ticker is None:
                log.error("cannot flatten %s: no market data", symbol)
                continue
            try:
                fill = self.close_position(
                    symbol, pos.side, pos.vol, ticker.last, contract,
                    position_id=pos.position_id,
                )
                portfolio.reduce_position(symbol, pos.vol, fill, "kill switch")
                fills.append(fill)
            except PositionGone:
                portfolio.drop(symbol)
            except BrokerError as exc:
                log.error("flatten failed for %s: %s", symbol, exc)
        return fills


__all__ = ["BacktestBroker", "LiveBroker", "BrokerError", "PositionGone"]
