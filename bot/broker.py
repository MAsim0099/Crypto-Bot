"""Brokers: paper (simulated) and live (real MEXC orders).

Both expose the same tiny interface so the engine does not care which one is
attached.  That is what lets you run the exact same strategy in simulation for
weeks and then switch to real money without changing a line of strategy code.

The live broker is deliberately paranoid:

* the order-placement response from MEXC does **not** contain fills, so every
  order is looked up again until it reaches a final state;
* a network error or HTTP 5xx on an order is *not* retried (MEXC says the
  execution status is unknown) - the order is looked up by client order id;
* quantities are floored to the exchange step size and never exceed the free
  balance on the account;
* after every restart the local book is reconciled against the exchange.
"""
from __future__ import annotations

import logging
import os
import time
import uuid

from .exchange.mexc import MexcClient, MexcError, floor_to
from .models import Fill, now_ms
from .util import round_step

log = logging.getLogger("broker")

# Order states that will not change any more.
_FINAL_STATES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}


class BrokerError(RuntimeError):
    pass


class PositionGone(BrokerError):
    """The exchange holds none of the base asset for this position.

    Usually means the position was closed manually on the MEXC website, or a
    previous sell filled but the local state was not saved.  The engine drops
    the local position instead of retrying forever.
    """


class PaperBroker:
    name = "paper"
    simulated = True

    def __init__(self, fee_pct: float = 0.1, slippage_bps: float = 5.0):
        self.fee_pct = float(fee_pct)
        self.slippage = float(slippage_bps) / 10_000.0

    def market_buy(
        self, symbol: str, quote_amount: float, ref_price: float, ts: int | None = None
    ) -> Fill:
        if quote_amount <= 0 or ref_price <= 0:
            raise BrokerError("invalid buy size")
        price = ref_price * (1.0 + self.slippage)
        qty = round_step(quote_amount / price, 8)
        if qty <= 0:
            raise BrokerError("buy size rounds to zero")
        quote = qty * price
        fee = quote * self.fee_pct / 100.0
        return Fill(
            symbol=symbol,
            side="BUY",
            qty=qty,
            price=price,
            quote=quote,
            fee=fee,
            ts=ts or now_ms(),
            order_id=f"paper-{uuid.uuid4().hex[:10]}",
            simulated=True,
        )

    def market_sell(
        self,
        symbol: str,
        qty: float,
        ref_price: float,
        ts: int | None = None,
        close_all: bool = False,
    ) -> Fill:
        if qty <= 0 or ref_price <= 0:
            raise BrokerError("invalid sell size")
        price = ref_price * (1.0 - self.slippage)
        quote = qty * price
        fee = quote * self.fee_pct / 100.0
        return Fill(
            symbol=symbol,
            side="SELL",
            qty=qty,
            price=price,
            quote=quote,
            fee=fee,
            ts=ts or now_ms(),
            order_id=f"paper-{uuid.uuid4().hex[:10]}",
            simulated=True,
        )

    def balance(self) -> dict[str, float]:
        return {}

    def price(self, symbol: str) -> float:
        raise BrokerError("paper broker has no price feed")


class LiveBroker:
    """Real orders. Read every line of this before you fund an account."""

    name = "live"
    simulated = False

    #: seconds to wait for a market order to reach a final state
    fill_timeout = 12.0

    def __init__(
        self,
        client: MexcClient,
        fee_pct: float = 0.1,
        quote_asset: str = "USDT",
        fill_timeout: float = 12.0,
    ):
        self.client = client
        self.fee_pct = float(fee_pct)
        self.quote_asset = quote_asset
        self.fill_timeout = float(fill_timeout)
        if not client.has_credentials:
            raise BrokerError("live mode requires MEXC_API_KEY and MEXC_API_SECRET in .env")
        if os.environ.get("LIVE_TRADING_CONFIRM", "").strip().upper() != "YES":
            raise BrokerError(
                "live trading is locked. Set LIVE_TRADING_CONFIRM=YES in .env "
                "once you understand the risk."
            )
        try:
            self.client.sync_time()
        except MexcError as exc:
            log.warning("time sync failed: %s", exc)

    # --------------------------------------------------------------- helpers
    def price(self, symbol: str) -> float:
        return self.client.price(symbol)

    def balance(self) -> dict[str, float]:
        return self.client.balances()

    def free_quote(self) -> float:
        return float(self.client.balances().get(self.quote_asset, 0.0) or 0.0)

    def reconcile(self, portfolio) -> dict:
        """Pull cash and position quantities from the exchange of record."""
        return reconcile_live(portfolio, self.client, self.quote_asset)

    # ------------------------------------------------------------ order state
    def _find_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
        tries: int = 1,
        delay: float = 0.4,
    ) -> dict | None:
        for attempt in range(max(1, tries)):
            try:
                return self.client.query_order(
                    symbol, order_id=order_id or None, client_order_id=client_order_id or None
                )
            except MexcError as exc:
                if attempt + 1 < tries:
                    time.sleep(delay)
                    continue
                log.debug("order lookup failed for %s (%s): %s", symbol, order_id or client_order_id, exc)
                return None
        return None

    def _await_fill(self, symbol: str, order_id: str, client_order_id: str) -> dict:
        """Poll until the order is final. Market orders normally fill instantly."""
        deadline = time.monotonic() + self.fill_timeout
        delay = 0.35
        last: dict | None = None
        while True:
            order = self._find_order(
                symbol, order_id=order_id, client_order_id=client_order_id
            )
            if order is not None:
                last = order
                status = str(order.get("status", "")).upper()
                executed = float(order.get("executedQty", 0) or 0)
                if status == "FILLED":
                    return order
                if status in _FINAL_STATES:
                    if executed > 0:
                        log.warning(
                            "%s: order %s ended %s with a partial fill of %.8f",
                            symbol,
                            order_id,
                            status,
                            executed,
                        )
                        return order
                    raise BrokerError(
                        f"{symbol}: order {order_id} ended {status} with nothing executed"
                    )
            if time.monotonic() >= deadline:
                break
            time.sleep(delay)
            delay = min(1.5, delay * 1.5)

        # Still open after the timeout: cancel and use whatever filled.
        log.warning(
            "%s: order %s not final after %.0fs, cancelling",
            symbol,
            order_id or client_order_id,
            self.fill_timeout,
        )
        try:
            self.client.cancel_order(
                symbol,
                order_id=order_id or None,
                client_order_id=None if order_id else client_order_id,
            )
        except MexcError as exc:
            log.warning("%s: cancel failed: %s", symbol, exc)

        final = self._find_order(
            symbol,
            order_id=order_id,
            client_order_id=client_order_id,
            tries=3,
            delay=0.5,
        )
        if final is None:
            raise BrokerError(
                f"{symbol}: cannot confirm order {order_id or client_order_id}; "
                "check MEXC open orders before retrying"
            )
        executed = float(final.get("executedQty", 0) or 0)
        if executed <= 0:
            raise BrokerError(
                f"{symbol}: order {order_id or client_order_id} did not fill "
                f"(status {final.get('status')})"
            )
        return final

    def _submit(self, symbol: str, side: str, **kwargs) -> dict:
        """Place one order and return its final, filled state.

        If the POST fails for an ambiguous reason, the order is looked up by the
        client order id we generated.  A duplicate is never sent.
        """
        client_order_id = f"cb{uuid.uuid4().hex[:16]}"
        log.info("LIVE %s %s %s", side, symbol, kwargs)
        try:
            resp = self.client.place_order(
                symbol=symbol, side=side, client_order_id=client_order_id, **kwargs
            )
        except MexcError as exc:
            # It may have reached the engine even though we saw an error.
            found = self._find_order(
                symbol, client_order_id=client_order_id, tries=3, delay=0.5
            )
            if found is None:
                if exc.ambiguous:
                    raise BrokerError(
                        f"{symbol} {side}: order outcome UNKNOWN ({exc}). "
                        f"Client order id {client_order_id}. Check MEXC before retrying."
                    ) from exc
                raise BrokerError(f"{symbol} {side} rejected by MEXC: {exc}") from exc
            log.warning(
                "%s %s: request failed (%s) but order %s exists - adopting it",
                side,
                symbol,
                exc,
                found.get("orderId"),
            )
            resp = found

        order_id = str(resp.get("orderId") or "")
        # The placement response has no status/executedQty on MEXC, so always
        # confirm through the query endpoint.
        return self._await_fill(symbol, order_id, client_order_id)

    # ------------------------------------------------------------- fill maths
    def _commissions(self, symbol: str, order_id: str, avg_price: float) -> tuple[float, float]:
        """Return (fee in quote asset, fee in base asset) from account trades.

        MEXC reports the actual commission per trade in ``myTrades``.  Fees can
        be charged in the received asset (base for a buy), in the quote asset,
        or in MX if the account has the MX discount enabled.
        """
        try:
            trades = self.client.my_trades(symbol, limit=50)
        except MexcError as exc:
            log.debug("myTrades(%s) failed: %s", symbol, exc)
            return 0.0, 0.0

        base = self.client.base_asset(symbol)
        fee_quote = 0.0
        fee_base = 0.0
        matched = 0
        for trade in trades or []:
            if str(trade.get("orderId")) != str(order_id):
                continue
            matched += 1
            try:
                commission = float(trade.get("commission", 0) or 0)
                price = float(trade.get("price", avg_price) or avg_price)
            except (TypeError, ValueError):
                continue
            if commission <= 0:
                continue
            asset = trade.get("commissionAsset")
            if asset == base:
                fee_base += commission
            elif asset == self.quote_asset:
                fee_quote += commission
            else:
                # Unknown fee asset (e.g. MX): value it at the trade price.
                fee_quote += commission * price
        if matched == 0:
            return 0.0, 0.0
        return fee_quote, fee_base

    def _fill_from_order(
        self, symbol: str, order: dict, ref_price: float, side: str
    ) -> Fill:
        executed = float(order.get("executedQty", 0) or 0)
        if executed <= 0:
            raise BrokerError(f"{symbol}: order {order.get('orderId')} has no executed quantity")
        quote_total = float(order.get("cummulativeQuoteQty", 0) or 0)
        if quote_total <= 0:
            price = float(order.get("price", 0) or 0) or ref_price
            quote_total = executed * price
        avg_price = quote_total / executed if executed > 0 else ref_price

        fee_quote, fee_base = self._commissions(
            symbol, str(order.get("orderId", "")), avg_price
        )
        if fee_quote <= 0 and fee_base <= 0:
            # No trade detail available: use the configured taker fee.
            fee_quote = quote_total * self.fee_pct / 100.0

        if side.upper() == "BUY":
            fee_base = min(fee_base, executed * 0.99)
            net_qty = executed - fee_base
            fee_quote += fee_base * avg_price
            if net_qty <= 0:
                raise BrokerError(f"{symbol}: fees consumed the whole buy")
        else:
            net_qty = executed
            fee_quote += fee_base * avg_price

        return Fill(
            symbol=symbol,
            side=side.upper(),
            qty=net_qty,
            price=avg_price,
            quote=quote_total,
            fee=fee_quote,
            ts=now_ms(),
            order_id=str(order.get("orderId", "")),
            simulated=False,
        )

    # ----------------------------------------------------------------- orders
    def market_buy(
        self,
        symbol: str,
        quote_amount: float,
        ref_price: float,
        ts: int | None = None,
    ) -> Fill:
        ok, why = self.client.is_tradable(symbol)
        if not ok:
            raise BrokerError(f"{symbol}: {why}")

        quote_decimals = self.client.quote_decimals(symbol)
        min_notional = self.client.min_notional(symbol, 1.0)
        quote_amount = floor_to(quote_amount, quote_decimals)

        # Never spend more than the account actually holds.  Keep a small
        # buffer in case the fee is charged in the quote asset.
        try:
            free = self.free_quote()
        except MexcError as exc:
            log.warning("could not read %s balance before buy: %s", self.quote_asset, exc)
            free = None
        if free is not None:
            spendable = floor_to(free / (1.0 + self.fee_pct / 100.0), quote_decimals)
            if quote_amount > spendable:
                log.warning(
                    "%s: buy trimmed %.6f -> %.6f (free %s %.6f)",
                    symbol,
                    quote_amount,
                    spendable,
                    self.quote_asset,
                    free,
                )
                quote_amount = spendable
        if quote_amount < min_notional:
            raise BrokerError(
                f"{symbol}: order {quote_amount:.6f} below exchange minimum "
                f"{min_notional} {self.quote_asset}"
            )

        order = self._submit(
            symbol,
            "BUY",
            order_type="MARKET",
            quote_quantity=quote_amount,
            quote_decimals=quote_decimals,
        )
        return self._fill_from_order(symbol, order, ref_price, "BUY")

    def market_sell(
        self,
        symbol: str,
        qty: float,
        ref_price: float,
        ts: int | None = None,
        close_all: bool = False,
    ) -> Fill:
        ok, why = self.client.is_tradable(symbol)
        if not ok:
            raise BrokerError(f"{symbol}: {why}")

        base = self.client.base_asset(symbol)
        decimals = self.client.qty_decimals(symbol)
        min_notional = self.client.min_notional(symbol, 1.0)

        balances = self.client.balances()
        free = float(balances.get(base, 0.0) or 0.0)
        if free <= 0:
            raise PositionGone(
                f"{symbol}: no free {base} on MEXC - position may have been "
                "closed manually"
            )

        sell_qty = floor_to(min(qty, free), decimals)
        if sell_qty <= 0:
            raise BrokerError(
                f"{symbol}: sell size rounds to zero (free {free} {base}, "
                f"step {10 ** -decimals})"
            )
        notional = sell_qty * ref_price
        if notional < min_notional:
            raise BrokerError(
                f"{symbol}: sell value {notional:.6f} {self.quote_asset} is below "
                f"the exchange minimum {min_notional} {self.quote_asset}"
            )

        order = self._submit(
            symbol,
            "SELL",
            order_type="MARKET",
            quantity=sell_qty,
            base_decimals=decimals,
        )
        return self._fill_from_order(symbol, order, ref_price, "SELL")


# ---------------------------------------------------------------------------
# reconciliation
# ---------------------------------------------------------------------------
def reconcile_live(portfolio, client: MexcClient, quote_asset: str = "USDT") -> dict:
    """Make the local portfolio match the exchange.

    * cash is set to the free quote balance,
    * a position whose base asset is gone is removed (closed manually),
    * a position holding less base than recorded is reduced to the real amount,
    * other assets in the account are reported but **never touched**.
    """
    balances = client.balances()
    free_quote = float(balances.get(quote_asset, 0.0) or 0.0)
    portfolio.cash = free_quote

    removed: list[str] = []
    adjusted: dict[str, tuple[float, float]] = {}
    tracked: set[str] = set()

    for symbol, pos in list(portfolio.positions.items()):
        try:
            base = client.base_asset(symbol)
            decimals = client.qty_decimals(symbol)
        except MexcError as exc:
            log.warning("reconcile: cannot inspect %s: %s", symbol, exc)
            continue
        tracked.add(base)
        free = float(balances.get(base, 0.0) or 0.0)
        if free <= 0:
            log.warning(
                "reconcile: %s has no %s balance on MEXC - removing local position",
                symbol,
                base,
            )
            del portfolio.positions[symbol]
            removed.append(symbol)
            continue
        if free + 1e-12 < pos.qty:
            new_qty = floor_to(free, decimals)
            if new_qty <= 0:
                del portfolio.positions[symbol]
                removed.append(symbol)
                continue
            log.warning(
                "reconcile: %s quantity %.8f -> %.8f (exchange balance)",
                symbol,
                pos.qty,
                new_qty,
            )
            adjusted[symbol] = (pos.qty, new_qty)
            pos.qty = new_qty

    extra = {
        asset: float(qty)
        for asset, qty in balances.items()
        if asset != quote_asset and qty > 0 and asset not in tracked
    }

    return {
        "cash": free_quote,
        "balances": balances,
        "removed": removed,
        "adjusted": adjusted,
        "extra": extra,
    }


def build_broker(mode: str, config, client: MexcClient | None = None):
    fee = float(config.get("risk.fee_pct", 0.1))
    slip = float(config.get("risk.slippage_bps", 5))
    if mode == "live":
        if client is None:
            raise BrokerError("live broker needs a MEXC client")
        return LiveBroker(
            client,
            fee_pct=fee,
            quote_asset=config.get("exchange.quote_asset", "USDT"),
            fill_timeout=float(config.get("exchange.fill_timeout", 12)),
        )
    return PaperBroker(fee_pct=fee, slippage_bps=slip)
