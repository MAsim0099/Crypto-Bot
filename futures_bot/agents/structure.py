"""Market-structure / SMC agent."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp
from .base import Agent


class StructureAgent(Agent):
    name = "structure"

    def analyze(self, state: MarketState) -> AgentReport:
        st = state.extra.get("structure")
        if st is None:
            return self.report(state, 0.0, 0.15, warnings=["no structure data"])

        evidence = list(getattr(st, "evidence", []))
        warnings = list(getattr(st, "warnings", []))
        bias = clamp(float(getattr(st, "bias", 0.0)) * 1.25)
        htf_st = state.extra.get("htf_structure")
        if htf_st is not None:
            htf_bias = clamp(float(getattr(htf_st, "bias", 0.0)) * 1.15)
            bias = clamp(0.75 * bias + 0.25 * htf_bias)
        trend = getattr(st, "trend", "range")
        bos = getattr(st, "bos", "")
        mss = getattr(st, "mss", "")
        sweep = getattr(st, "sweep", "")
        zone = getattr(st, "zone_label", "equilibrium")

        # A clean break + shift is a much stronger statement than a trend label.
        clarity = 0.25
        if bos:
            clarity += 0.20
        if mss:
            clarity += 0.25
        if sweep:
            clarity += 0.15
        if trend != "range":
            clarity += 0.15
        if zone in {"premium", "discount"}:
            clarity += 0.05
        confidence = clamp(0.25 + clarity * 0.7, 0.0, 0.92)

        if htf_st is not None:
            htf_trend = getattr(htf_st, "trend", "range")
            if trend != "range" and htf_trend != "range" and trend != htf_trend:
                confidence *= 0.75
                warnings.append(f"structure ({trend}) conflicts with HTF ({htf_trend})")

        if trend == "range" and not (bos or mss or sweep):
            confidence *= 0.75
            warnings.append("range-bound, structure has little edge")

        # Trading against a premium/discount extreme is lower quality.
        if bias > 0 and zone == "premium":
            bias *= 0.85
            warnings.append("long into premium pricing")
        if bias < 0 and zone == "discount":
            bias *= 0.85
            warnings.append("short into discount pricing")

        return self.report(
            state, clamp(bias), confidence, evidence, warnings,
            meta={
                "trend": trend, "bos": bos, "mss": mss, "sweep": sweep,
                "zone": zone,
                "premium_discount": round(float(getattr(st, "premium_discount", 0.5)), 3),
                "support": getattr(st, "support", 0.0),
                "resistance": getattr(st, "resistance", 0.0),
            },
        )


__all__ = ["StructureAgent"]
