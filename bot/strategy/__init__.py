"""The ensemble: blends every strategy into one conviction score.

Why an ensemble?
----------------
Any single indicator has a regime where it fails.  Trend following gets
chopped to pieces in a range; mean reversion gets run over in a trend.  By
weighting the schools *by regime* and requiring broad agreement before
risking money, the bot trades less often and only when several independent
views line up - which is exactly what a disciplined human does.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..models import MarketContext, Vote, clamp
from .classic import (
    BreakoutStrategy,
    HtfTrendStrategy,
    MeanReversionStrategy,
    MomentumStrategy,
    SentimentStrategy,
    TrendStrategy,
    VolumeStrategy,
)

log = logging.getLogger("strategy")


@dataclass
class EnsembleResult:
    symbol: str
    score: float
    votes: list[Vote]
    regime: str
    regime_strength: float
    threshold: float
    blocked: bool = False
    block_reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def direction(self) -> str:
        if self.score >= self.threshold:
            return "LONG"
        if self.score <= -self.threshold:
            return "SHORT"
        return "FLAT"

    def summary(self) -> str:
        bits = " | ".join(f"{v.name}={v.score:+.2f}" for v in self.votes)
        return f"{self.symbol} {self.regime} score={self.score:+.2f} [{bits}]"


class Ensemble:
    def __init__(self, config):
        self.config = config
        self.strategies = [
            HtfTrendStrategy(),
            TrendStrategy(),
            MomentumStrategy(),
            MeanReversionStrategy(),
            BreakoutStrategy(),
            VolumeStrategy(),
            SentimentStrategy(),
        ]
        self.base_weights: dict[str, float] = dict(
            config.get("strategy.weights", {}) or {}
        )
        self.regime_weights: dict[str, dict[str, float]] = dict(
            config.get("strategy.regime_weights", {}) or {}
        )
        self.entry_score = float(config.get("strategy.entry_score", 0.35))
        self.high_vol_penalty = float(
            config.get("strategy.high_vol_score_penalty", 0.12)
        )
        self.news_risk_off = float(config.get("news.risk_off_threshold", -0.40))
        self.allow_short = bool(config.get("strategy.allow_short", False))

    # ------------------------------------------------------------------ main
    def evaluate(
        self,
        ctx: MarketContext,
        book_imbalance: float | None = None,
    ) -> EnsembleResult:
        votes: list[Vote] = []
        weights = self._weights_for(ctx.regime)

        for strat in self.strategies:
            try:
                vote = strat.evaluate(ctx)
            except Exception as exc:  # a broken strategy must not kill the loop
                log.debug("strategy %s failed on %s: %s", strat.name, ctx.symbol, exc)
                continue
            if vote is None:
                continue
            vote.weight = weights.get(vote.name, vote.weight)
            votes.append(vote)

        total_w = sum(v.weight for v in votes)
        raw = sum(v.score * v.weight for v in votes) / total_w if total_w else 0.0

        notes: list[str] = []

        # order book tilt is a small, short-lived edge, never the main driver
        if book_imbalance is not None:
            raw += clamp(book_imbalance, -1, 1) * 0.06
            if abs(book_imbalance) > 0.25:
                notes.append(
                    "book pressure " + ("buy" if book_imbalance > 0 else "sell")
                )

        # volatility regime: demand more agreement before acting
        threshold = self.entry_score
        if ctx.regime == "high_vol":
            threshold += self.high_vol_penalty
            notes.append("high volatility, higher bar")

        score = clamp(raw)

        blocked = False
        reason = ""
        if not self.allow_short and score <= -threshold:
            blocked = True
            reason = "short signal ignored (spot is long-only)"
        if ctx.sentiment <= self.news_risk_off and score > 0:
            blocked = True
            reason = f"news risk-off ({ctx.sentiment:+.2f})"
        # hard veto: never buy against a clearly falling higher timeframe
        if ctx.htf_trend <= -0.6 and score < 0.55:
            blocked = True
            reason = f"higher timeframe downtrend ({ctx.htf_trend:+.2f})"

        return EnsembleResult(
            symbol=ctx.symbol,
            score=score,
            votes=votes,
            regime=ctx.regime,
            regime_strength=ctx.regime_strength,
            threshold=threshold,
            blocked=blocked,
            block_reason=reason,
            notes=notes,
        )

    # --------------------------------------------------------------- helpers
    def _weights_for(self, regime: str) -> dict[str, float]:
        merged = dict(self.base_weights)
        override = self.regime_weights.get(regime)
        if override:
            merged.update(override)
        return merged

    def agreement(self, result: EnsembleResult) -> float:
        """Fraction of weighted votes pointing the same way. 0..1."""
        if not result.votes:
            return 0.0
        sign = 1.0 if result.score >= 0 else -1.0
        aligned = sum(
            v.weight for v in result.votes if v.score * sign > 0.05
        )
        total = sum(v.weight for v in result.votes)
        return aligned / total if total else 0.0
