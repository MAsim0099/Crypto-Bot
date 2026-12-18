"""Risk management: the component with authority to reject any trade.

Key rules
---------
* position size is derived from the stop distance, never from available
  margin (leverage changes margin, not risk);
* a stop must sit *before* the estimated liquidation price with a buffer;
  if the exchange maximum leverage makes that impossible the engine steps the
  leverage down to the highest safe value (and says so);
* exchange minimums are respected - a 1 USDT wallet often cannot open a
  contract, and the bot then does nothing instead of forcing a trade;
* every hard limit (daily loss, drawdown, consecutive losses, exposure,
  margin, cooldown) can veto an entry.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .models import Contract, MarketState, Position, Sizing, clamp, now_ms
from .util import fmt_usd, utc_day


@dataclass
class RiskCheck:
    ok: bool
    reason: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason, "warnings": self.warnings}


@dataclass
class LeverageChoice:
    leverage: int
    requested: int
    safe: int
    reduced: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "leverage": self.leverage, "requested": self.requested,
            "safe": self.safe, "reduced": self.reduced, "reason": self.reason,
        }


class RiskManager:
    def __init__(self, config):
        self.cfg = config
        self.risk_pct = float(config.get("risk.risk_per_trade_pct", 2.0))
        self.max_positions = int(config.get("risk.max_positions", 2))
        self.max_exposure_pct = float(config.get("risk.max_exposure_pct", 250.0))
        self.max_margin_pct = float(config.get("risk.max_margin_pct", 55.0))
        self.daily_loss_pct = float(config.get("risk.daily_loss_limit_pct", 12.0))
        self.max_drawdown_pct = float(config.get("risk.max_drawdown_pct", 25.0))
        self.consecutive_limit = int(config.get("risk.consecutive_loss_limit", 4))
        self.same_setup_loss_limit = int(config.get("risk.same_setup_loss_limit", 2))
        self.loss_cooldown_min = float(config.get("risk.cooldown_minutes_after_loss", 5))
        self.exit_cooldown_min = float(config.get("risk.cooldown_minutes_after_exit", 1))
        self.max_trades_day = max(0, int(config.get("risk.max_trades_per_day", 40)))
        self.leverage_mode = str(config.get("risk.leverage_mode", "max"))
        self.fixed_leverage = int(config.get("risk.fixed_leverage", 20))
        self.leverage_cap = int(config.get("risk.leverage_cap", 500))
        self.liquidation_buffer = float(config.get("risk.liquidation_buffer", 0.45))
        self.min_liq_distance = float(config.get("risk.min_liquidation_distance_pct", 0.75))
        self.contract_risk_tolerance = float(config.get("risk.min_contract_risk_tolerance", 2.0))
        self.slippage_bps = float(config.get("risk.slippage_bps", 3))
        self.fee_fallback = float(config.get("risk.fee_pct_fallback", 0.02)) / 100.0
        self.min_fee_multiple = float(config.get("risk.min_fee_multiple", 1.5))
        self.max_funding = float(config.get("risk.max_funding_rate", 0.003))
        self.max_per_base = int(config.get("risk.max_positions_per_base", 1))
        self.max_symbol_exposure_pct = float(config.get("risk.max_symbol_exposure_pct", 200.0))
        self.allow_opposite = bool(config.get("risk.allow_opposite_positions", False))
        self.min_free_margin_pct = float(config.get("risk.min_free_margin_pct", 20.0))
        self.min_stop_pct = float(config.get("strategy.min_stop_pct", 0.12))
        self.max_stop_pct = float(config.get("strategy.max_stop_pct", 1.30))
        self.take_profit_r = float(config.get("strategy.take_profit_r", 1.7))

    # ------------------------------------------------------------- leverage
    def choose_leverage(self, contract: Contract, stop_pct: float) -> LeverageChoice:
        max_allowed = max(1, int(contract.max_leverage))
        if self.leverage_mode == "fixed":
            requested = int(self.fixed_leverage)
        elif self.leverage_mode == "cap":
            requested = min(max_allowed, max(1, self.leverage_cap))
        else:
            requested = max_allowed
        requested = max(int(contract.min_leverage), min(requested, max_allowed))

        stop_frac = max(1e-6, stop_pct / 100.0)
        mmr = max(1e-6, contract.mmr)
        denom = stop_frac / max(0.05, 1.0 - self.liquidation_buffer) + mmr
        safe = int(math.floor(1.0 / denom)) if denom > 0 else max_allowed
        safe = max(int(contract.min_leverage), min(safe, max_allowed))

        if requested > safe:
            return LeverageChoice(
                leverage=safe, requested=requested, safe=safe, reduced=True,
                reason=(
                    f"{requested}x would liquidate before the {stop_pct:.2f}% stop; "
                    f"using {safe}x (max safe)"
                ),
            )
        return LeverageChoice(leverage=requested, requested=requested, safe=safe)

    def leverage_for(self, contract: Contract, stop_pct: float) -> int:
        return self.choose_leverage(contract, stop_pct).leverage

    # --------------------------------------------------------------- sizing
    def plan(
        self,
        state: MarketState,
        side: str,
        equity: float,
        available: float,
        stop_pct: float,
        reward_risk: float | None = None,
        existing_symbol_exposure: float = 0.0,
    ) -> Sizing:
        contract = state.contract
        price = state.price or state.ticker.mid
        side = side.upper()
        if side not in {"LONG", "SHORT"}:
            return Sizing(False, symbol=state.symbol, side=side, reason="invalid side")
        if price <= 0 or equity <= 0:
            return Sizing(False, symbol=state.symbol, side=side, reason="no price or equity")
        stop_pct = clamp(float(stop_pct), self.min_stop_pct, self.max_stop_pct)
        rr = max(1.0, float(reward_risk if reward_risk is not None else self.take_profit_r))

        lev = self.choose_leverage(contract, stop_pct)
        leverage = lev.leverage
        risk_amount = equity * self.risk_pct / 100.0
        stop_distance = price * stop_pct / 100.0
        per_contract_risk = stop_distance * contract.contract_size
        if per_contract_risk <= 0:
            return Sizing(False, symbol=state.symbol, side=side, reason="invalid contract size")

        vol_risk = risk_amount / per_contract_risk
        max_margin = min(available, equity * self.max_margin_pct / 100.0)
        if max_margin <= 0:
            return Sizing(False, symbol=state.symbol, side=side, reason="no available margin")
        vol_margin = max_margin * leverage / (price * contract.contract_size)
        symbol_cap = equity * self.max_symbol_exposure_pct / 100.0
        remaining_symbol = max(0.0, symbol_cap - existing_symbol_exposure)
        vol_symbol = remaining_symbol / (price * contract.contract_size) if remaining_symbol > 0 else 0.0

        vol = min(vol_risk, vol_margin, vol_symbol) if vol_symbol > 0 else min(vol_risk, vol_margin)
        vol = contract.round_volume(vol, "down")

        warnings: list[str] = []
        if vol < contract.min_vol:
            candidate = contract.round_volume(contract.min_vol, "up")
            candidate_risk = candidate * per_contract_risk
            candidate_notional = candidate * contract.contract_size * price
            candidate_margin = candidate_notional / leverage
            min_notional = contract.min_vol * contract.contract_size * price
            max_contract_risk = risk_amount * self.contract_risk_tolerance
            if candidate_risk > max_contract_risk:
                rejection_reason = (
                    f"exchange minimum risk {fmt_usd(candidate_risk)} exceeds "
                    f"the {fmt_usd(max_contract_risk)} contract-risk tolerance"
                )
            elif candidate_margin > max_margin:
                rejection_reason = (
                    f"exchange minimum requires {fmt_usd(candidate_margin)} margin; "
                    f"available sizing margin is {fmt_usd(max_margin)}"
                )
            elif candidate_notional > remaining_symbol:
                rejection_reason = (
                    f"exchange minimum notional {fmt_usd(candidate_notional)} exceeds "
                    f"remaining per-symbol exposure cap {fmt_usd(remaining_symbol)}"
                )
            else:
                vol = candidate
                warnings.append(
                    f"rounded up to the exchange minimum ({contract.min_vol:g} contracts, "
                    f"~{fmt_usd(candidate_notional)})"
                )
            if vol < contract.min_vol:
                return Sizing(
                    False, symbol=state.symbol, side=side, leverage=leverage,
                    reason=(
                        f"exchange minimum is {contract.min_vol:g} contracts "
                        f"(~{fmt_usd(min_notional)} notional); {rejection_reason}"
                    ),
                    stop_distance_pct=stop_pct,
                )

        notional = contract.notional(vol, price)
        margin = notional / leverage if leverage else 0.0
        if margin > available + 1e-12:
            return Sizing(
                False, symbol=state.symbol, side=side, vol=vol, notional=notional,
                margin=margin, leverage=leverage,
                reason=f"required margin {fmt_usd(margin)} > available {fmt_usd(available)}",
            )

        stop_price = price * (1.0 - stop_pct / 100.0) if side == "LONG" else price * (1.0 + stop_pct / 100.0)
        take_price = (
            price * (1.0 + stop_pct * rr / 100.0) if side == "LONG"
            else price * (1.0 - stop_pct * rr / 100.0)
        )
        liq_price = contract.liquidation_price(side, price, leverage)
        liq_distance = abs(price - liq_price) / price * 100.0 if price else 0.0

        fee_rate = contract.taker_fee if contract.taker_fee > 0 else self.fee_fallback
        fee_round_trip = notional * fee_rate * 2.0 + notional * (self.slippage_bps / 10_000.0) * 2.0
        actual_risk = stop_distance * contract.contract_size * vol
        expected_profit = actual_risk * rr
        if fee_round_trip <= 0:
            fee_round_trip = notional * self.fee_fallback * 2.0

        if liq_distance < self.min_liq_distance:
            return Sizing(
                False, symbol=state.symbol, side=side, vol=vol, notional=notional,
                margin=margin, leverage=leverage, stop_distance_pct=stop_pct,
                liquidation_price=liq_price, liquidation_distance_pct=liq_distance,
                reason=f"liquidation only {liq_distance:.2f}% away (minimum {self.min_liq_distance:.2f}%)",
            )
        if stop_pct >= liq_distance * (1.0 - self.liquidation_buffer):
            return Sizing(
                False, symbol=state.symbol, side=side, vol=vol, notional=notional,
                margin=margin, leverage=leverage, stop_distance_pct=stop_pct,
                liquidation_price=liq_price, liquidation_distance_pct=liq_distance,
                reason=(
                    f"stop {stop_pct:.2f}% is too close to liquidation {liq_distance:.2f}% "
                    f"(buffer {self.liquidation_buffer:.0%})"
                ),
            )
        if actual_risk < fee_round_trip * 2.0:
            return Sizing(
                False, symbol=state.symbol, side=side, vol=vol, notional=notional,
                margin=margin, leverage=leverage, stop_distance_pct=stop_pct,
                fee_round_trip=fee_round_trip,
                reason=(
                    f"1R risk {fmt_usd(actual_risk)} is too small relative to "
                    f"round-trip costs {fmt_usd(fee_round_trip)} (need >= 2.0x)"
                ),
            )
        if expected_profit < fee_round_trip * self.min_fee_multiple:
            return Sizing(
                False, symbol=state.symbol, side=side, vol=vol, notional=notional,
                margin=margin, leverage=leverage, stop_distance_pct=stop_pct,
                fee_round_trip=fee_round_trip,
                reason=(
                    f"expected profit {fmt_usd(expected_profit)} does not cover "
                    f"{self.min_fee_multiple:.1f}x round-trip costs {fmt_usd(fee_round_trip)}"
                ),
            )

        return Sizing(
            ok=True,
            symbol=state.symbol,
            side=side,
            vol=vol,
            notional=notional,
            margin=margin,
            leverage=leverage,
            stop_price=contract.round_price(stop_price),
            take_profit=contract.round_price(take_price),
            liquidation_price=liq_price,
            liquidation_distance_pct=liq_distance,
            stop_distance_pct=stop_pct,
            risk_amount=actual_risk,
            fee_round_trip=fee_round_trip,
            reason=lev.reason,
        )

    # ----------------------------------------------------------- entry gate
    def _same_setup_stop_outs(
        self, portfolio, symbol: str, strategy: str, side: str,
    ) -> int:
        """Trailing count of today's stop-outs for one symbol+strategy+side."""
        if not strategy:
            return 0
        today = utc_day(portfolio.now())
        streak = 0
        for trade in reversed(getattr(portfolio, "trades", []) or []):
            if (
                trade.symbol != symbol
                or trade.side != side
                or trade.strategy != strategy
            ):
                continue
            closed = int(getattr(trade, "closed_ts", 0) or 0)
            if closed and utc_day(closed) != today:
                continue
            reason = str(getattr(trade, "reason", "") or "").strip().lower()
            if trade.pnl < 0 and reason.startswith("stop"):
                streak += 1
            else:
                break
        return streak

    def can_enter(
        self,
        state: MarketState,
        side: str,
        sizing: Sizing,
        portfolio,
        prices: dict[str, float] | None = None,
        strategy: str = "",
    ) -> RiskCheck:
        prices = prices or {}
        side = side.upper()
        warnings: list[str] = []
        if not sizing.ok:
            return RiskCheck(False, sizing.reason)

        equity = portfolio.equity(prices)
        if equity <= 0:
            return RiskCheck(False, "account equity is zero")

        # daily loss
        day_pnl = portfolio.realized_today()
        day_pct = day_pnl / max(1e-12, portfolio.day_start_equity or portfolio.starting_balance) * 100.0
        if day_pct <= -self.daily_loss_pct:
            return RiskCheck(False, f"daily loss limit hit ({day_pct:.2f}%)")
        today = utc_day(portfolio.now())
        loss_streak_today = 0
        for trade in reversed(getattr(portfolio, "trades", []) or []):
            closed_ts = int(getattr(trade, "closed_ts", 0) or 0)
            if not closed_ts or utc_day(closed_ts) != today:
                break
            if float(getattr(trade, "pnl", 0.0) or 0.0) < 0:
                loss_streak_today += 1
            else:
                break
        if self.consecutive_limit > 0 and loss_streak_today >= self.consecutive_limit:
            return RiskCheck(
                False,
                f"{loss_streak_today} consecutive losses today "
                f"(limit {self.consecutive_limit}; resets at UTC day rollover)",
            )
        drawdown = portfolio.drawdown_pct(equity)
        if drawdown >= self.max_drawdown_pct:
            return RiskCheck(False, f"maximum drawdown reached ({drawdown:.1f}%)")
        if self.max_trades_day > 0 and portfolio.trade_count_today() >= self.max_trades_day:
            return RiskCheck(False, f"daily trade cap reached ({self.max_trades_day})")

        # cooldowns
        if portfolio.last_loss_ts:
            since = (portfolio.now() - portfolio.last_loss_ts) / 60_000.0
            if since < self.loss_cooldown_min:
                return RiskCheck(False, f"loss cooldown ({since:.1f}/{self.loss_cooldown_min:.0f} min)")
        if portfolio.last_exit_ts:
            since = (portfolio.now() - portfolio.last_exit_ts) / 60_000.0
            if since < self.exit_cooldown_min:
                return RiskCheck(False, f"exit cooldown ({since:.1f}/{self.exit_cooldown_min:.0f} min)")

        if self.same_setup_loss_limit > 0 and strategy:
            stop_outs = self._same_setup_stop_outs(
                portfolio, state.symbol, strategy, side,
            )
            if stop_outs >= self.same_setup_loss_limit:
                return RiskCheck(
                    False,
                    f"{stop_outs} consecutive stop-outs today on "
                    f"{state.symbol} {strategy} {side} "
                    f"(limit {self.same_setup_loss_limit})",
                )

        # position count / duplicates / opposite
        positions = portfolio.positions
        if len(positions) >= self.max_positions:
            return RiskCheck(False, f"maximum simultaneous positions ({self.max_positions})")
        base = state.contract.base
        same_base = [p for p in positions.values() if p.symbol.split("_")[0] == base]
        if len(same_base) >= self.max_per_base:
            return RiskCheck(False, f"already holding {base}")
        existing = positions.get(state.symbol)
        if existing:
            if not self.allow_opposite and existing.side != side:
                return RiskCheck(False, f"opposite {existing.side} position already open on {state.symbol}")
            if existing.side == side:
                return RiskCheck(False, f"already long/short {state.symbol}")

        # exposure and margin
        used_notional = sum(
            abs(p.vol) * prices.get(p.symbol, p.entry_price) * p._contract_size
            for p in positions.values()
        )
        new_exposure = used_notional + sizing.notional
        max_exposure = equity * self.max_exposure_pct / 100.0
        if new_exposure > max_exposure:
            return RiskCheck(
                False,
                f"aggregate exposure {fmt_usd(new_exposure)} > {fmt_usd(max_exposure)}",
            )
        used_margin = sum(p.margin for p in positions.values())
        if used_margin + sizing.margin > equity * self.max_margin_pct / 100.0 + 1e-12:
            return RiskCheck(False, "margin limit would be exceeded")
        free_after = equity - used_margin - sizing.margin
        if free_after < equity * self.min_free_margin_pct / 100.0:
            return RiskCheck(False, "free-margin buffer would be breached")

        # market gates
        spread = state.ticker.spread_bps()
        if spread > float(self.cfg.get("market.max_spread_bps", 18)):
            return RiskCheck(False, f"spread {spread:.1f}bps too wide")
        if state.contract.state != 0:
            return RiskCheck(False, "contract is not trading")
        funding_rate = state.funding.rate if state.funding else state.ticker.funding_rate
        if funding_rate is not None:
            if side == "LONG" and funding_rate > self.max_funding:
                return RiskCheck(False, f"funding {funding_rate*100:.3f}% too expensive for longs")
            if side == "SHORT" and funding_rate < -self.max_funding:
                return RiskCheck(False, f"funding {funding_rate*100:.3f}% too expensive for shorts")

        return RiskCheck(True, "ok", warnings)

    # -------------------------------------------------------------- exits
    def trailing_stop(self, pos: Position, price: float) -> float | None:
        trail_after = float(self.cfg.get("strategy.trail_after_r", 0.8))
        if pos.r_multiple(price) < trail_after:
            return None
        mult = float(self.cfg.get("strategy.trailing_atr_mult", 1.2))
        atr = float(pos.__dict__.get("_atr", 0.0) or 0.0)
        if atr <= 0:
            return None
        if pos.side == "LONG":
            return price - atr * mult
        return price + atr * mult


__all__ = ["RiskManager", "RiskCheck", "LeverageChoice"]
