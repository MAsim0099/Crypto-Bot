"""Strategy framework: every "school of trading" is a small, testable vote."""
from __future__ import annotations

import math
from typing import Protocol

from ..models import MarketContext, Vote, clamp


def squash(x: float, scale: float = 1.0) -> float:
    """Map any real number into (-1, 1) smoothly."""
    if scale == 0:
        return 0.0
    return math.tanh(x / scale)


def norm(value: float | None, low: float, high: float) -> float:
    """Linear map [low, high] -> [-1, 1], clipped. None -> 0."""
    if value is None or high == low:
        return 0.0
    return clamp((value - low) / (high - low) * 2.0 - 1.0)


def atr_pct(ctx: MarketContext) -> float:
    """ATR as a percentage of price. The universal volatility yardstick."""
    a = ctx.last("atr14")
    if not a or ctx.price <= 0:
        return 0.0
    return a / ctx.price * 100.0


class Strategy(Protocol):
    name: str

    def evaluate(self, ctx: MarketContext) -> Vote | None: ...


class BaseStrategy:
    name = "base"

    def vote(self, score: float, weight: float, reason: str) -> Vote:
        return Vote(name=self.name, score=clamp(score), weight=weight, reason=reason)

    def evaluate(self, ctx: MarketContext) -> Vote | None:  # pragma: no cover
        raise NotImplementedError
