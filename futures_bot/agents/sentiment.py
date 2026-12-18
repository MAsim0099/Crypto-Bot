"""Market-sentiment agent (Fear & Greed and positioning extremes)."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp
from .base import Agent


class SentimentAgent(Agent):
    name = "sentiment"

    def analyze(self, state: MarketState) -> AgentReport:
        macro = state.news.macro_view
        fng = int(macro.fear_greed or 50)
        evidence: list[str] = []
        warnings: list[str] = []

        # Contrarian at the tails only when not fighting an established trend.
        regime = state.extra.get("regime")
        trend = getattr(regime, "trend", "range") if regime is not None else "range"
        if fng <= 20:
            if trend == "bearish":
                bias = 0.0
                warnings.append(f"extreme fear ({fng}) in active downtrend - contrarian long suppressed")
            else:
                bias = 0.20
                evidence.append(f"extreme fear ({fng}) - mild contrarian long bias")
        elif fng <= 35:
            bias = 0.10 if trend != "bearish" else 0.0
            evidence.append(f"fear ({fng})")
        elif fng >= 80:
            if trend == "bullish":
                bias = 0.0
                warnings.append(f"extreme greed ({fng}) in active uptrend - contrarian short suppressed")
            else:
                bias = -0.20
                evidence.append(f"extreme greed ({fng}) - mild contrarian short bias")
        elif fng >= 65:
            bias = -0.08 if trend != "bullish" else 0.0
            evidence.append(f"greed ({fng})")
        else:
            bias = clamp((fng - 50) / 50.0 * 0.12)
            evidence.append(f"fear & greed neutral ({fng})")

        # Retail crowding proxies from funding.
        rate = state.funding.rate if state.funding else state.ticker.funding_rate
        if rate is not None and abs(rate) > 0.0008:
            bias = clamp(bias - clamp(rate / 0.003) * 0.18)
            evidence.append(f"funding positioning {rate*100:+.3f}%")

        confidence = 0.35
        if macro.ts:
            confidence = 0.50 if abs(fng - 50) >= 15 else 0.35
        else:
            warnings.append("sentiment feed unavailable, using neutral prior")

        # Social sentiment is not scraped; say so instead of inventing a score.
        warnings.append("social-media sentiment is not measured (no paid API)")
        return self.report(
            state, bias, confidence, evidence, warnings,
            meta={"fear_greed": fng, "risk_on": round(macro.risk_on, 3)},
        )


__all__ = ["SentimentAgent"]
