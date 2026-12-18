"""Central decision engine: combine every agent into one structured view."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..models import AgentReport, MarketState, clamp
from .base import Agent
from .futures_agent import FuturesAgent
from .fundamental import FundamentalAgent
from .news import NewsAgent
from .sentiment import SentimentAgent
from .structure import StructureAgent
from .technical import TechnicalAgent
from .whale import WhaleAgent


@dataclass
class Ensemble:
    bias: float = 0.0
    confidence: float = 0.0
    side: str = "NONE"
    score: float = 0.0
    reports: list[AgentReport] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocked: bool = False
    block_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "bias": round(self.bias, 4),
            "confidence": round(self.confidence, 4),
            "side": self.side,
            "score": round(self.score, 4),
            "blocked": self.blocked,
            "block_reason": self.block_reason,
            "reasons": self.reasons[:10],
            "warnings": self.warnings[:10],
            "agents": [r.to_dict() for r in self.reports],
        }

    def by_name(self, name: str) -> AgentReport | None:
        return next((r for r in self.reports if r.agent == name), None)


class CentralDecisionEngine:
    """Weighted expert aggregation with explicit limitations."""

    def __init__(self, config):
        self.cfg = config
        self.weights: dict[str, float] = dict(config.get("agents.weights") or {})
        self.news_cap = float(config.get("agents.news_weight_cap", 0.18))
        self.stale_penalty = float(config.get("agents.stale_data_penalty", 0.25))
        self.min_confidence = float(config.get("agents.min_confidence", 0.52))
        self.require_structure = bool(config.get("agents.require_structure_alignment", False))
        self.agents: list[Agent] = [
            TechnicalAgent(config),
            StructureAgent(config),
            FuturesAgent(config),
            WhaleAgent(config),
            NewsAgent(config),
            SentimentAgent(config),
            FundamentalAgent(config),
        ]

    def assess(self, state: MarketState) -> Ensemble:
        reports = []
        for agent in self.agents:
            try:
                report = agent.analyze(state)
            except Exception as exc:  # one bad agent must not stop trading decisions
                report = AgentReport(
                    agent=agent.name, bias=0.0, confidence=0.0,
                    warnings=[f"agent failed: {exc}"], ts=state.ts,
                )
            reports.append(report)

        weighted: list[tuple[float, float, AgentReport]] = []
        for report in reports:
            name = report.agent
            base = float(self.weights.get(name, 0.0))
            if name == "news":
                base = min(base, self.news_cap)
            if base <= 0:
                continue
            weight = base * max(0.05, report.confidence)
            if report.stale:
                weight *= max(0.0, 1.0 - self.stale_penalty)
            weighted.append((report.bias, weight, report))

        total_w = sum(w for _, w, _ in weighted)
        bias = sum(b * w for b, w, _ in weighted) / total_w if total_w else 0.0
        confidence = (
            sum(r.confidence * w for _, w, r in weighted) / total_w if total_w else 0.0
        )

        directional = [(b, w) for b, w, _ in weighted if abs(b) > 0.05]
        if directional:
            side_sign = 1 if bias >= 0 else -1
            agree = sum(w for b, w in directional if (b > 0) == (side_sign > 0))
            consensus = agree / sum(w for _, w in directional)
        else:
            consensus = 0.0

        confidence = clamp(confidence * (0.55 + 0.45 * consensus), 0.0, 1.0)
        bias = clamp(bias)
        side = "LONG" if bias >= 0.08 else "SHORT" if bias <= -0.08 else "NONE"

        reasons: list[str] = []
        warnings: list[str] = []
        for report in sorted(reports, key=lambda r: r.confidence * abs(r.bias), reverse=True):
            reasons.extend(report.evidence[:2])
            warnings.extend(report.warnings[:1])

        blocked = False
        block_reason = ""
        regime = state.extra.get("regime")
        if regime is not None and side != "NONE":
            trend = getattr(regime, "trend", "range")
            strength = float(getattr(regime, "trend_strength", 0.0))
            if side == "LONG" and trend == "bearish" and strength > 0.45:
                bias *= 0.65
                warnings.append("long against a strong bearish regime")
            if side == "SHORT" and trend == "bullish" and strength > 0.45:
                bias *= 0.65
                warnings.append("short against a strong bullish regime")
            if getattr(regime, "risk_state", "") == "risk_off":
                warnings.append("risk-off regime blocks new risk")
                blocked = True
                block_reason = "risk-off regime"

        htf_trend = state.extra.get("htf_trend")
        if htf_trend is not None and side != "NONE":
            htf = float(htf_trend)
            if side == "LONG" and htf <= -0.45:
                bias *= 0.65
                warnings.append(f"long opposes HTF downtrend ({htf:+.2f})")
            elif side == "SHORT" and htf >= 0.45:
                bias *= 0.65
                warnings.append(f"short opposes HTF uptrend ({htf:+.2f})")

        if state.extra.get("news_shock"):
            blocked = True
            block_reason = "market-moving shock headline"
            warnings.append(str(state.extra.get("news_shock_reason", "shock headline")))

        bias = clamp(bias)
        side = "LONG" if bias >= 0.08 else "SHORT" if bias <= -0.08 else "NONE"
        score = clamp(abs(bias) * confidence, 0.0, 1.0)

        if self.require_structure and side != "NONE":
            structure = next((r for r in reports if r.agent == "structure"), None)
            if structure and (structure.bias > 0) != (side == "LONG") and abs(structure.bias) > 0.15:
                blocked = True
                block_reason = "structure disagrees with the aggregate"
                warnings.append(block_reason)

        return Ensemble(
            bias=bias,
            confidence=confidence,
            side=side,
            score=score,
            reports=reports,
            reasons=reasons[:10],
            warnings=warnings[:10],
            blocked=blocked,
            block_reason=block_reason,
        )


__all__ = ["CentralDecisionEngine", "Ensemble"]
