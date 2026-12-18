"""Position management: stops, targets, trailing, time and regime exits."""
from __future__ import annotations

from typing import Optional

from .models import Decision, MarketState, Position, now_ms
from .util import interval_seconds


class TradeManager:
    def __init__(self, config):
        self.cfg = config
        self.take_profit_r = float(config.get("strategy.take_profit_r", 1.7))
        self.trail_after_r = float(config.get("strategy.trail_after_r", 0.8))
        self.trailing_atr_mult = float(config.get("strategy.trailing_atr_mult", 1.2))
        self.breakeven_after_r = float(config.get("strategy.breakeven_after_r", 0.8))
        self.profit_lock_min_r = float(config.get("strategy.profit_lock_min_r", 1.5))
        self.profit_lock_giveback = float(config.get("strategy.profit_lock_giveback", 0.5))
        self.trailing_take_profit = bool(config.get("strategy.trailing_take_profit", True))
        self.target_trail_after_r = float(config.get("strategy.target_trail_after_r", 1.0))
        self.max_hold_bars = int(config.get("strategy.max_hold_bars", 144))
        self.interval = str(config.get("market.primary_interval", "Min5"))
        self.interval_seconds = interval_seconds(self.interval)
        self.partial_take_r = float(config.get("strategy.partial_take_r", 0.0))
        self.partial_pct = float(config.get("strategy.partial_take_pct", 0.0))
        self.news_exit = bool(config.get("strategy.news_shock_exit", True))

    def manage(
        self, state: MarketState, pos: Position, ensemble=None,
    ) -> Decision:
        price = state.price or pos.entry_price
        pos._atr = state.atr
        pos.bars_held = max(0, int(((state.ts or now_ms()) - pos.opened_ts) / (self.interval_seconds * 1000)))
        r = pos.r_multiple(price)

        # Keep favorable extremes so trailing levels follow the market's actual
        # excursion, not only the latest tick/close.
        latest = state.primary[-1] if state.primary else None
        # A candle can start before the fill. Ignore its range until a later
        # candle so pre-entry highs/lows cannot move a newly opened position.
        use_candle_extreme = bool(latest and latest.ts > pos.opened_ts)
        if pos.side == "LONG":
            favorable = max(
                price,
                latest.high if use_candle_extreme else price,
                pos.peak_price or pos.entry_price,
            )
            pos.peak_price = favorable
            favorable_r = (favorable - pos.entry_price) / max(1e-12, abs(pos.entry_price - pos.initial_stop))
        else:
            favorable = min(
                price,
                latest.low if use_candle_extreme else price,
                pos.trough_price or pos.entry_price,
            )
            pos.trough_price = favorable
            favorable_r = (pos.entry_price - favorable) / max(1e-12, abs(pos.initial_stop - pos.entry_price))

        # ---- hard stop first: never negotiate with a losing position
        candle_stop_hit = bool(
            use_candle_extreme and latest and (
                (pos.side == "LONG" and latest.low <= pos.stop)
                or (pos.side == "SHORT" and latest.high >= pos.stop)
            )
        )
        if pos.side == "LONG" and (price <= pos.stop or candle_stop_hit):
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"stop hit at {pos.stop:.6g}", f"R {r:+.2f}"],
                meta={"stop": True, "exit_price": min(price, pos.stop), "r": r},
            )
        if pos.side == "SHORT" and (price >= pos.stop or candle_stop_hit):
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"stop hit at {pos.stop:.6g}", f"R {r:+.2f}"],
                meta={"stop": True, "exit_price": max(price, pos.stop), "r": r},
            )

        # ---- market shock: bank whatever is there and stand aside
        if self.news_exit and state.extra.get("news_shock"):
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=["market-moving shock headline", "risk reduction"],
                meta={"shock": True, "r": r},
            )

        # ---- funding against the position close to settlement
        funding = state.funding
        if funding and funding.rate:
            pay = (
                (pos.side == "LONG" and funding.rate > 0)
                or (pos.side == "SHORT" and funding.rate < 0)
            )
            if pay and abs(funding.rate) >= float(self.cfg.get("risk.max_funding_rate", 0.003)) and r > 0:
                return Decision(
                    action="EXIT", symbol=pos.symbol, side=pos.side,
                    reasons=[f"funding {funding.rate*100:+.3f}% against the position"],
                    meta={"funding": True, "r": r},
                )

        # ---- structure / regime invalidation (only cut early if trade has not moved cleanly into profit)
        st = state.extra.get("structure")
        if st is not None and r < 0.25:
            if pos.side == "LONG" and getattr(st, "mss", "") == "bearish":
                return Decision(
                    action="EXIT", symbol=pos.symbol, side=pos.side,
                    reasons=["bearish market-structure shift invalidated the long"],
                    meta={"invalidation": True, "r": r},
                )
            if pos.side == "SHORT" and getattr(st, "mss", "") == "bullish":
                return Decision(
                    action="EXIT", symbol=pos.symbol, side=pos.side,
                    reasons=["bullish market-structure shift invalidated the short"],
                    meta={"invalidation": True, "r": r},
                )

        # ---- time stop (do not let a scalp become a bag)
        if self.max_hold_bars > 0 and pos.bars_held >= self.max_hold_bars:
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"time stop after {pos.bars_held} bars", f"R {r:+.2f}"],
                meta={"time_stop": True, "r": r},
            )

        # ---- partial take (optional, off by default for tiny accounts)
        if (
            self.partial_take_r > 0 and self.partial_pct > 0
            and r >= self.partial_take_r and pos.tp_hit == 0
        ):
            return Decision(
                action="TRIM", symbol=pos.symbol, side=pos.side,
                reasons=[f"partial take at {r:+.2f}R"],
                meta={"pct": self.partial_pct, "r": r},
            )

        moves: list[str] = []
        new_stop = pos.stop
        atr = state.atr or 0.0

        # ---- breakeven (plus a small fee buffer)
        if not pos.breakeven_done and favorable_r >= self.breakeven_after_r:
            buffer = pos.entry_price * 0.0008
            be = pos.entry_price + buffer if pos.side == "LONG" else pos.entry_price - buffer
            if (pos.side == "LONG" and be > new_stop) or (pos.side == "SHORT" and be < new_stop):
                new_stop = be
                moves.append("break-even")

        # ---- trailing stop
        if atr > 0 and favorable_r >= self.trail_after_r:
            trail = favorable - atr * self.trailing_atr_mult if pos.side == "LONG" else favorable + atr * self.trailing_atr_mult
            if (pos.side == "LONG" and trail > new_stop) or (pos.side == "SHORT" and trail < new_stop):
                new_stop = trail
                moves.append(f"trail {self.trailing_atr_mult:.1f}xATR")

        # ---- profit lock: never give back more than half of a 1.5R+ winner
        if favorable_r >= self.profit_lock_min_r:
            lock_r = max(0.0, favorable_r * (1.0 - self.profit_lock_giveback))
            risk = abs(pos.entry_price - pos.initial_stop)
            lock = pos.entry_price + risk * lock_r if pos.side == "LONG" else pos.entry_price - risk * lock_r
            if (pos.side == "LONG" and lock > new_stop) or (pos.side == "SHORT" and lock < new_stop):
                new_stop = lock
                moves.append(f"profit lock {lock_r:.2f}R")

        stop_changed = abs(new_stop - pos.stop) > 1e-12
        new_target = pos.take_profit
        target_changed = False
        initial_risk = abs(pos.entry_price - pos.initial_stop)
        if (
            self.trailing_take_profit and stop_changed
            and favorable_r >= self.target_trail_after_r and initial_risk > 0
        ):
            # Extend the target by one original reward:risk distance beyond the
            # newly protected stop. The target only advances when protection
            # tightens; it never moves farther away on every tick.
            candidate = (
                new_stop + initial_risk * self.take_profit_r
                if pos.side == "LONG"
                else new_stop - initial_risk * self.take_profit_r
            )
            if (pos.side == "LONG" and candidate > pos.take_profit) or (
                pos.side == "SHORT" and candidate < pos.take_profit
            ):
                new_target = state.contract.round_price(
                    candidate, "up" if pos.side == "LONG" else "down",
                )
                target_changed = True
                moves.append("extend take-profit with locked stop")

        # If a newly tightened stop has already been crossed, honor it now.
        if pos.side == "LONG" and price <= new_stop:
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"trailing stop hit at {new_stop:.6g}", f"R {r:+.2f}"],
                meta={"stop": True, "r": r},
            )
        if pos.side == "SHORT" and price >= new_stop:
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"trailing stop hit at {new_stop:.6g}", f"R {r:+.2f}"],
                meta={"stop": True, "r": r},
            )

        # Check the possibly extended target after updating the protective stop.
        if new_target > 0 and (
            (pos.side == "LONG" and price >= new_target)
            or (pos.side == "SHORT" and price <= new_target)
        ):
            return Decision(
                action="EXIT", symbol=pos.symbol, side=pos.side,
                reasons=[f"take profit at {new_target:.6g}", f"R {r:+.2f}"],
                meta={"take_profit": True, "r": r},
            )

        if stop_changed or target_changed:
            breakeven_now = new_stop >= pos.entry_price if pos.side == "LONG" else new_stop <= pos.entry_price
            return Decision(
                action="MOVE_LEVELS" if target_changed else "MOVE_STOP",
                symbol=pos.symbol, side=pos.side,
                reasons=moves or ["move stop"],
                meta={
                    "stop": new_stop,
                    "take_profit": new_target,
                    "breakeven": breakeven_now and not pos.breakeven_done,
                    "r": r,
                },
            )

        return Decision(action="HOLD", symbol=pos.symbol, side=pos.side)


__all__ = ["TradeManager"]
