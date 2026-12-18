"""Futures-market agent: funding, open interest, basis, volume."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp
from .base import Agent


class FuturesAgent(Agent):
    name = "futures"

    def analyze(self, state: MarketState) -> AgentReport:
        evidence: list[str] = []
        warnings: list[str] = []
        parts: list[tuple[float, float]] = []

        funding = state.funding
        rate = funding.rate if funding else state.ticker.funding_rate
        max_rate = max(1e-6, abs(funding.max_rate) if funding and funding.max_rate else 0.0018)
        if rate is not None:
            normalized = clamp(rate / max_rate)
            # Crowded longs pay; that is a contrarian warning, not a trend call.
            parts.append((-normalized * 0.85, 0.25))
            if normalized > 0.45:
                warnings.append(f"funding crowded long ({rate*100:.3f}%)")
            elif normalized < -0.45:
                warnings.append(f"funding crowded short ({rate*100:.3f}%)")
            evidence.append(f"funding {rate*100:+.4f}%")

        price_change = state.ticker.rise_fall_rate * 100.0
        oi_change = state.oi_change_pct
        if abs(oi_change) > 0.01:
            # price/OI matrix: new positioning vs liquidation/covering
            if price_change > 0 and oi_change > 0:
                parts.append((0.80, 0.30))
                evidence.append("price up with rising open interest (new longs)")
            elif price_change > 0 and oi_change < 0:
                parts.append((0.30, 0.15))
                evidence.append("price up on falling open interest (short covering)")
            elif price_change < 0 and oi_change > 0:
                parts.append((-0.80, 0.30))
                evidence.append("price down with rising open interest (new shorts)")
            elif price_change < 0 and oi_change < 0:
                parts.append((-0.30, 0.15))
                evidence.append("price down on falling open interest (long exit)")
        else:
            warnings.append("open interest change not sampled yet")

        if funding and funding.index_price > 0:
            basis = (funding.fair_price - funding.index_price) / funding.index_price * 100.0
            parts.append((clamp(basis / 0.35), 0.15))
            evidence.append(f"basis {basis:+.3f}%")

        amount = state.ticker.amount24
        if amount > 0:
            # liquidity is a precondition, not a direction
            strong = amount >= 50_000_000
            evidence.append(f"24h turnover ${amount/1e6:.1f}m")
            if not strong:
                warnings.append("moderate futures turnover")

        if not parts:
            return self.report(state, 0.0, 0.2, warnings=warnings or ["no futures data"])

        total = sum(w for _, w in parts)
        bias = sum(v * w for v, w in parts) / total if total else 0.0
        confidence = clamp(
            0.28 + 0.20 * min(1.0, abs(rate) / max_rate)
            + 0.18 * min(1.0, abs(oi_change) / 2.0)
            + 0.12 * min(1.0, amount / 100_000_000),
            0.0, 0.85,
        )
        if funding is None:
            confidence *= 0.7
        return self.report(
            state, clamp(bias), confidence, evidence, warnings,
            meta={
                "funding_rate": rate,
                "oi_change_pct": oi_change,
                "next_settle": funding.next_settle_time if funding else 0,
            },
        )


__all__ = ["FuturesAgent"]
