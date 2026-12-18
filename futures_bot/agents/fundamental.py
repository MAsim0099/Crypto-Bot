"""Fundamental / macro agent: dollar, yields, liquidity backdrop."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp
from .base import Agent


class FundamentalAgent(Agent):
    name = "fundamental"

    def analyze(self, state: MarketState) -> AgentReport:
        macro = state.news.macro_view
        evidence: list[str] = []
        warnings: list[str] = []
        if not macro.ts:
            return self.report(
                state, 0.0, 0.15,
                warnings=["macro data unavailable (DXY / yields / F&G)"],
            )

        bias = clamp(0.55 * macro.risk_on - 0.20 * macro.dxy_trend - 0.20 * macro.yields_trend)
        evidence.append(
            f"risk-on score {macro.risk_on:+.2f}, DXY {macro.dxy_trend:+.2f}, "
            f"US10Y {macro.yields_trend:+.2f}"
        )
        if macro.dxy_trend > 0.3:
            evidence.append("dollar strength is a headwind for crypto")
        elif macro.dxy_trend < -0.3:
            evidence.append("dollar weakness is a tailwind for crypto")
        if macro.yields_trend > 0.3:
            warnings.append("rising yields tighten global liquidity")
        if macro.risk_on <= -0.45:
            warnings.append("macro regime is risk-off")

        confidence = 0.55
        if macro.warnings:
            confidence *= 0.8
            warnings.extend(macro.warnings[:2])
        return self.report(
            state, bias, confidence, evidence, warnings,
            meta=macro.to_dict(),
        )


__all__ = ["FundamentalAgent"]
