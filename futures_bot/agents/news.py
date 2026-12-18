"""News and geopolitical intelligence agent."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp, now_ms
from ..util import age_seconds
from .base import Agent


class NewsAgent(Agent):
    name = "news"

    def analyze(self, state: MarketState) -> AgentReport:
        news = state.news
        evidence: list[str] = []
        warnings: list[str] = []
        if not news.count:
            return self.report(
                state, 0.0, 0.1,
                warnings=["no headlines available (network or feeds down)"],
                meta={"count": 0},
            )

        age = age_seconds(news.ts)
        stale = age > max(1800, int(self.cfg.get("news.refresh_minutes", 10)) * 180)
        combined = news.combined()
        # News is an overlay: cap its directional pull even when it is loud.
        bias = clamp(combined * 0.75)
        confidence = clamp(news.confidence * 0.85, 0.0, 0.80)
        if stale:
            confidence *= 0.6
            warnings.append(f"headlines are {age/60:.0f} minutes old")

        evidence.append(
            f"crypto {news.crypto:+.2f}, macro {news.macro:+.2f}, "
            f"geopolitics {news.geopolitical:+.2f} ({news.count} headlines)"
        )
        if news.label in {"very positive", "very negative"}:
            evidence.append(f"tone is {news.label}")

        macro = news.macro_view
        evidence.append(
            f"fear & greed {macro.fear_greed}, DXY trend {macro.dxy_trend:+.2f}, "
            f"10y trend {macro.yields_trend:+.2f}"
        )
        if macro.risk_on <= -0.35:
            warnings.append("macro backdrop is risk-off")
            bias = clamp(bias - 0.10)
        elif macro.risk_on >= 0.35:
            evidence.append("macro backdrop is risk-on")
            bias = clamp(bias + 0.05)

        shock = bool(state.extra.get("news_shock"))
        if shock:
            warnings.append(state.extra.get("news_shock_reason", "market shock headline"))
            bias = clamp(bias - 0.25)
            confidence = max(confidence, 0.6)

        top = sorted(news.headlines, key=lambda h: abs(h.score) * (1.0 + h.published / 1e15), reverse=True)[:3]
        for item in top:
            evidence.append(f"{item.source}: {item.title[:120]}")

        return self.report(
            state, bias, confidence, evidence, warnings,
            meta={
                "count": news.count,
                "crypto": round(news.crypto, 3),
                "macro": round(news.macro, 3),
                "geopolitical": round(news.geopolitical, 3),
                "shock": shock,
            },
        )


__all__ = ["NewsAgent"]
