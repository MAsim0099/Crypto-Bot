"""Agent interface and shared scoring helpers."""
from __future__ import annotations

from typing import Any, Iterable

from ..models import AgentReport, MarketState, clamp, now_ms


class Agent:
    name = "agent"
    kind = "generic"

    def __init__(self, config):
        self.cfg = config
        self.min_confidence = float(config.get("agents.min_confidence", 0.52))

    def analyze(self, state: MarketState) -> AgentReport:  # pragma: no cover
        raise NotImplementedError

    # ------------------------------------------------------------- helpers
    def report(
        self,
        state: MarketState,
        bias: float,
        confidence: float,
        evidence: Iterable[str] | None = None,
        warnings: Iterable[str] | None = None,
        meta: dict[str, Any] | None = None,
        stale: bool = False,
    ) -> AgentReport:
        return AgentReport(
            agent=self.name,
            bias=clamp(bias),
            confidence=clamp(confidence, 0.0, 1.0),
            evidence=list(evidence or [])[:8],
            warnings=list(warnings or [])[:5],
            ts=state.ts or now_ms(),
            stale=stale,
            meta=dict(meta or {}),
        )


def agreement(values: Iterable[float]) -> float:
    vals = [v for v in values if v is not None]
    if not vals:
        return 0.0
    mean = sum(vals) / len(vals)
    if mean == 0:
        return 0.0
    same = sum(1 for v in vals if (v > 0) == (mean > 0))
    return same / len(vals)


def weighted_average(pairs: Iterable[tuple[float, float]]) -> float:
    total = 0.0
    weight = 0.0
    for value, w in pairs:
        if w <= 0:
            continue
        total += value * w
        weight += w
    return total / weight if weight else 0.0


__all__ = ["Agent", "agreement", "weighted_average"]
