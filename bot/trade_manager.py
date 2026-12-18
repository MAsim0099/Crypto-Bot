"""The trade manager: the closest thing to a human trader in the codebase.

A beginner sets a stop and a target and stares at the screen.
A professional *manages* the position:

  1. takes partial profit at the first target,
  2. moves the stop to breakeven so a winner cannot become a loser,
  3. trails the remainder behind structure / ATR,
  4. locks in profit if the market gives back too much of an open gain,
  5. leaves early when the reason for the trade disappears (signal flip,
     momentum decay, news shock),
  6. cuts a trade that goes nowhere instead of tying up capital forever.

That behaviour is what "closing trades by itself, in profit" actually means in
practice.  There is no magic exit price; there is a process.
"""
from __future__ import annotations

import logging

from .models import Decision, MarketContext, Position
from .news import NewsSnapshot
from .strategy import Ensemble, EnsembleResult

log = logging.getLogger("trade_manager")


class TradeManager:
    def __init__(self, config, ensemble: Ensemble):
        r = config.get("risk", {}) or {}
        self.breakeven_after_r = float(r.get("breakeven_after_r", 1.0))
        self.trail_atr_mult = float(r.get("trail_atr_mult", 3.0))
        self.trail_after_r = float(r.get("trail_after_r", 1.0))
        self.profit_lock_giveback = float(r.get("profit_lock_giveback_pct", 50.0)) / 100.0
        self.profit_lock_min_r = float(r.get("profit_lock_min_r", 2.0))
        self.max_hold_bars = int(r.get("max_hold_bars", 240))
        self.time_stop_min_r = float(r.get("time_stop_min_r", 0.3))
        self.partials = [float(x) for x in (r.get("partial_exit_pct") or [0.5, 0.3])]
        self.exit_score = float(config.get("strategy.exit_score", -0.10))
        self.news_risk_off = float(config.get("news.risk_off_threshold", -0.40))
        self.ensemble = ensemble

    # ------------------------------------------------------------------ main
    def manage(
        self,
        ctx: MarketContext,
        pos: Position,
        result: EnsembleResult | None = None,
        news: NewsSnapshot | None = None,
    ) -> Decision:
        price = ctx.price
        if price <= 0:
            return Decision("HOLD", reason="no price")

        pos.peak_price = max(pos.peak_price, price)
        pos.trough_price = min(pos.trough_price, price)

        r_now = pos.r_multiple(price)
        r_peak = (pos.peak_price - pos.entry_price) / pos.risk_per_unit
        atr = ctx.last("atr14") or 0.0

        # 1. hard stop ------------------------------------------------------
        if price <= pos.stop:
            return Decision(
                "EXIT",
                score=r_now,
                reason=f"stop hit ({r_now:+.2f}R)",
                meta={"tag": "stop_loss"},
            )

        # 2. take-profit ladder ---------------------------------------------
        if pos.tp_hit < len(pos.take_profits) and price >= pos.take_profits[pos.tp_hit]:
            idx = pos.tp_hit
            if idx < len(self.partials):
                return Decision(
                    "PARTIAL",
                    score=r_now,
                    reason=f"TP{idx+1} reached ({r_now:+.2f}R), taking {self.partials[idx]*100:.0f}%",
                    meta={"tag": f"tp{idx+1}", "pct": self.partials[idx]},
                )
            return Decision(
                "EXIT",
                score=r_now,
                reason=f"final target TP{idx+1} reached ({r_now:+.2f}R)",
                meta={"tag": f"tp{idx+1}"},
            )

        # 3. move stop to breakeven after +1R -------------------------------
        if not pos.breakeven_done and r_now >= self.breakeven_after_r:
            new_stop = pos.entry_price * 1.001  # cover fees, never a loser
            if new_stop > pos.stop:
                return Decision(
                    "MOVE_STOP",
                    score=r_now,
                    reason=f"breakeven after {r_now:+.2f}R",
                    meta={"stop": new_stop, "breakeven": True},
                )

        # 4. trail the runner ------------------------------------------------
        if r_now >= self.trail_after_r and atr > 0:
            chandelier = pos.peak_price - atr * self.trail_atr_mult
            floor = pos.entry_price if pos.breakeven_done else pos.initial_stop
            trail = max(pos.stop, chandelier, floor)
            if trail > pos.stop * (1 + 1e-9):
                return Decision(
                    "MOVE_STOP",
                    score=r_now,
                    reason=f"trailing stop to {trail:.6f} ({r_now:+.2f}R)",
                    meta={"stop": trail},
                )

        # 5. profit lock: do not give back the whole open gain ---------------
        if r_peak >= self.profit_lock_min_r and r_now > 0 and r_now < r_peak * (1.0 - self.profit_lock_giveback):
            return Decision(
                "EXIT",
                score=r_now,
                reason=(
                    f"profit lock: peak {r_peak:+.2f}R now {r_now:+.2f}R "
                    f"(gave back >{self.profit_lock_giveback*100:.0f}%)"
                ),
                meta={"tag": "profit_lock"},
            )

        # 6. the reason for the trade disappeared ----------------------------
        if result is not None and result.score <= self.exit_score:
            # a big winner gets more rope than a fresh trade
            threshold = self.exit_score - 0.25 if r_now >= 1.5 else self.exit_score
            if result.score <= threshold:
                return Decision(
                    "EXIT",
                    score=result.score,
                    reason=f"signal flipped (score {result.score:+.2f})",
                    meta={"tag": "signal_flip"},
                )

        # 7. momentum decay while in profit ----------------------------------
        if r_now > 0.15:
            decay = self._momentum_decay(ctx)
            if decay:
                return Decision(
                    "EXIT",
                    score=r_now,
                    reason="momentum decayed, banking the gain",
                    meta={"tag": "momentum_decay"},
                )

        # 8. time stop --------------------------------------------------------
        if pos.bars_held >= self.max_hold_bars and r_now < self.time_stop_min_r:
            return Decision(
                "EXIT",
                score=r_now,
                reason=f"time stop after {pos.bars_held} bars ({r_now:+.2f}R)",
                meta={"tag": "time_stop"},
            )

        # 9. news shocks ------------------------------------------------------
        if news is not None:
            if news.shock and r_now > -0.5:
                return Decision(
                    "EXIT",
                    score=r_now,
                    reason=f"news shock: {news.shock_reason}",
                    meta={"tag": "news_shock"},
                )
            if news.score <= self.news_risk_off and r_now > 0.2:
                return Decision(
                    "EXIT",
                    score=r_now,
                    reason=f"risk-off news ({news.score:+.2f}), protecting profit",
                    meta={"tag": "news_risk_off"},
                )

        return Decision("HOLD", score=r_now, reason="holding")

    # --------------------------------------------------------------- helpers
    def _momentum_decay(self, ctx: MarketContext) -> bool:
        hist = ctx.ind.get("macd_hist") or []
        recent = [v for v in hist[-3:] if v is not None]
        if len(recent) < 3:
            return False
        falling = recent[0] > recent[1] > recent[2]
        rsi = ctx.last("rsi14")
        stoch = ctx.last("stoch_k")
        weak = (rsi is not None and rsi < 50) or (stoch is not None and stoch < 45)
        return falling and weak
