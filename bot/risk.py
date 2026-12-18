"""Risk management: the part that keeps you in business.

Every rule here exists because it is a known way traders blow up:
  - betting too much on one idea           -> risk_per_trade_pct
  - holding too many correlated coins      -> max_positions / max_exposure
  - revenge trading after a loss           -> cooldown_after_loss
  - overtrading in chop                    -> max_trades_per_day
  - giving back a whole day's gains        -> daily_loss_limit / profit target
  - trading when fees exceed the edge      -> min_edge_multiple
  - sizing below the exchange minimum      -> min_notional
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .models import MarketContext, Position, now_ms
from .portfolio import Portfolio

log = logging.getLogger("risk")


@dataclass
class Sizing:
    ok: bool
    qty: float = 0.0
    notional: float = 0.0
    stop_distance: float = 0.0
    stop_price: float = 0.0
    risk_amount: float = 0.0
    reason: str = ""


class RiskManager:
    def __init__(self, config):
        r = config.get("risk", {}) or {}
        self.risk_pct = float(r.get("risk_per_trade_pct", 1.5))
        self.max_positions = int(r.get("max_positions", 3))
        self.max_exposure_pct = float(r.get("max_exposure_pct", 85))
        self.max_position_pct = float(r.get("max_position_pct", 40))
        self.daily_loss_limit_pct = float(r.get("daily_loss_limit_pct", 5.0))
        self.daily_profit_target_pct = float(r.get("daily_profit_target_pct", 0.0))
        self.max_trades_per_day = int(r.get("max_trades_per_day", 30))
        self.cooldown_loss_min = float(r.get("cooldown_minutes_after_loss", 15))
        self.cooldown_exit_min = float(r.get("cooldown_minutes_after_exit", 5))
        self.atr_stop_mult = float(r.get("atr_stop_mult", 2.0))
        self.take_profit_r = [float(x) for x in (r.get("take_profit_r") or [1.0, 2.0, 3.5])]
        self.partials = [float(x) for x in (r.get("partial_exit_pct") or [0.5, 0.3])]
        self.breakeven_after_r = float(r.get("breakeven_after_r", 1.0))
        self.trail_atr_mult = float(r.get("trail_atr_mult", 3.0))
        self.trail_after_r = float(r.get("trail_after_r", 1.0))
        self.profit_lock_giveback = float(r.get("profit_lock_giveback_pct", 45.0))
        self.max_hold_bars = int(r.get("max_hold_bars", 240))
        self.time_stop_min_r = float(r.get("time_stop_min_r", 0.3))
        self.min_notional = float(r.get("min_notional", 1.0))
        self.fee_pct = float(r.get("fee_pct", 0.1))
        self.slippage_bps = float(r.get("slippage_bps", 5))
        self.min_edge_multiple = float(r.get("min_edge_multiple", 1.0))
        self.qty_decimals = int(r.get("qty_decimals", 8))

    # ---------------------------------------------------------------- market
    def check_market(self, ctx: MarketContext, min_bars: int = 210) -> tuple[bool, str]:
        if len(ctx.candles) < min_bars:
            return False, f"not enough history ({len(ctx.candles)}/{min_bars})"
        atr = ctx.last("atr14")
        if not atr or atr <= 0:
            return False, "ATR unavailable"
        if ctx.price <= 0:
            return False, "bad price"
        atr_pct = atr / ctx.price * 100.0
        if atr_pct < 0.01:
            return False, "market is dead (ATR too small)"
        if atr_pct > 8.0:
            return False, "too volatile to size safely (ATR > 8%)"
        return True, ""

    # ------------------------------------------------------------- portfolio
    def check_portfolio(
        self, pf: Portfolio, prices: dict[str, float], now: int | None = None
    ) -> tuple[bool, str]:
        now = now or now_ms()

        if pf.halted_today:
            return False, f"halted today: {pf.halt_reason}"

        day_pct = pf.day_pnl_pct(prices)
        if self.daily_loss_limit_pct > 0 and day_pct <= -self.daily_loss_limit_pct:
            pf.halt(f"daily loss limit hit ({day_pct:.2f}%)")
            return False, "daily loss limit hit"

        if self.daily_profit_target_pct > 0 and day_pct >= self.daily_profit_target_pct:
            pf.halt(f"daily profit target reached ({day_pct:.2f}%)")
            return False, "daily profit target reached"

        if pf.trades_today >= self.max_trades_per_day:
            return False, f"max trades per day reached ({self.max_trades_per_day})"

        if len(pf.positions) >= self.max_positions:
            return False, f"max positions reached ({self.max_positions})"

        if pf.last_loss_ts:
            since = (now - pf.last_loss_ts) / 60_000
            if since < self.cooldown_loss_min:
                return False, f"cooling off after loss ({since:.0f}/{self.cooldown_loss_min:.0f}m)"

        if pf.last_exit_ts:
            since = (now - pf.last_exit_ts) / 60_000
            if since < self.cooldown_exit_min:
                return False, f"cooling off after exit ({since:.0f}/{self.cooldown_exit_min:.0f}m)"

        equity = pf.equity(prices)
        exposure = pf.exposure(prices)
        if equity > 0 and exposure / equity * 100.0 >= self.max_exposure_pct:
            return False, f"max exposure reached ({exposure/equity*100:.0f}%)"

        return True, ""

    # ----------------------------------------------------------------- sizing
    def size(
        self,
        pf: Portfolio,
        prices: dict[str, float],
        symbol: str,
        price: float,
        atr: float,
    ) -> Sizing:
        equity = pf.equity(prices)
        if equity <= 0 or price <= 0 or atr <= 0:
            return Sizing(False, reason="no equity / bad inputs")

        stop_distance = atr * self.atr_stop_mult
        if stop_distance <= 0:
            return Sizing(False, reason="zero stop distance")

        # 1. risk based size: lose at most risk_pct of equity if the stop hits
        risk_amount = equity * self.risk_pct / 100.0
        qty = risk_amount / stop_distance

        # 2. fee aware: the first target must clear round-trip costs
        stop_pct = stop_distance / price * 100.0
        round_trip_cost = 2 * self.fee_pct + 2 * (self.slippage_bps / 100.0)
        if stop_pct < round_trip_cost * self.min_edge_multiple:
            return Sizing(
                False,
                reason=(
                    f"edge too thin: stop {stop_pct:.2f}% vs costs "
                    f"{round_trip_cost:.2f}%"
                ),
            )

        # 3. caps
        max_by_position = equity * self.max_position_pct / 100.0
        exposure = pf.exposure(prices)
        max_by_exposure = max(0.0, equity * self.max_exposure_pct / 100.0 - exposure)
        max_by_cash = pf.cash / (1.0 + self.fee_pct / 100.0)

        notional = qty * price
        notional = min(notional, max_by_position, max_by_exposure, max_by_cash)
        if notional <= 0:
            return Sizing(False, reason="no room (cash/exposure limits)")

        qty = round(notional / price, self.qty_decimals)
        notional = qty * price

        if notional < self.min_notional:
            return Sizing(
                False,
                reason=f"below exchange minimum ({notional:.4f} < {self.min_notional})",
            )

        return Sizing(
            ok=True,
            qty=qty,
            notional=notional,
            stop_distance=stop_distance,
            stop_price=price - stop_distance,
            risk_amount=qty * stop_distance,
            reason="ok",
        )

    def build_position(
        self,
        symbol: str,
        qty: float,
        entry_price: float,
        stop_price: float,
        entry_fee: float,
        score: float,
        reason: str,
        ts: int | None = None,
    ) -> Position:
        risk = max(entry_price - stop_price, 1e-12)
        tps = [entry_price + r * risk for r in self.take_profit_r]
        return Position(
            symbol=symbol,
            qty=qty,
            entry_price=entry_price,
            quote_invested=qty * entry_price,
            opened_ts=ts or now_ms(),
            stop=stop_price,
            initial_stop=stop_price,
            initial_qty=qty,
            take_profits=tps,
            peak_price=entry_price,
            trough_price=entry_price,
            fees_paid=entry_fee,
            entry_score=score,
            entry_reason=reason,
        )

    # ------------------------------------------------------------------ misc
    def max_bars(self) -> int:
        return self.max_hold_bars

    def describe(self) -> dict[str, Any]:
        return {
            "risk_per_trade_pct": self.risk_pct,
            "max_positions": self.max_positions,
            "max_exposure_pct": self.max_exposure_pct,
            "atr_stop_mult": self.atr_stop_mult,
            "take_profit_r": self.take_profit_r,
            "partials": self.partials,
            "trail_atr_mult": self.trail_atr_mult,
            "daily_loss_limit_pct": self.daily_loss_limit_pct,
            "min_edge_multiple": self.min_edge_multiple,
        }
