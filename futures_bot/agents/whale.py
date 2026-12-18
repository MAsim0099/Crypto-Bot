"""Whale / liquidity agent: order-book pressure, depth and crowding."""
from __future__ import annotations

from ..models import AgentReport, MarketState, clamp
from .base import Agent


class WhaleAgent(Agent):
    name = "whale"

    def analyze(self, state: MarketState) -> AgentReport:
        evidence: list[str] = []
        warnings: list[str] = []
        parts: list[tuple[float, float]] = []

        ob = state.orderbook
        if ob is None:
            return self.report(
                state, 0.0, 0.2,
                warnings=["order book unavailable - liquidity unverified"],
            )

        imbalance = ob.imbalance(levels=15)
        parts.append((clamp(imbalance * 1.2), 0.40))
        evidence.append(f"book imbalance {imbalance:+.2f}")
        if imbalance > 0.35:
            evidence.append("bids dominate the top of the book")
        elif imbalance < -0.35:
            evidence.append("asks dominate the top of the book")

        depth = ob.depth_usdt(state.contract, levels=15)
        target = max(5_000.0, float(self.cfg.get("risk.max_symbol_exposure_pct", 200.0)) * 2.0)
        depth_ratio = depth / target if target else 0.0
        if depth_ratio < 0.6:
            warnings.append(f"thin book (${depth:,.0f} within 15 levels)")
        else:
            evidence.append(f"${depth:,.0f} book depth")

        spread = ob.spread_bps()
        if spread > float(self.cfg.get("market.max_spread_bps", 18)):
            warnings.append(f"wide spread {spread:.1f}bps")

        # Extreme open-interest growth with a large candle is crowding.
        oi_change = state.oi_change_pct
        move = state.ticker.rise_fall_rate * 100.0
        if abs(oi_change) > 1.5 and abs(move) > 0.5:
            direction = 1 if move > 0 else -1
            # new positioning in the direction of the move is momentum, but a
            # very large OI jump raises squeeze risk.
            parts.append((direction * clamp(abs(move) / 3.0, 0.35, 0.90), 0.20))
            evidence.append(f"open interest {oi_change:+.2f}% with {move:+.2f}% move")
            if abs(oi_change) > 5:
                warnings.append("open interest change is extreme (squeeze risk)")

        if not parts:
            return self.report(state, 0.0, 0.25, warnings=warnings)

        total = sum(w for _, w in parts)
        bias = sum(v * w for v, w in parts) / total if total else 0.0
        confidence = clamp(
            0.25 + 0.25 * min(1.0, abs(imbalance) / 0.6)
            + 0.20 * min(1.0, depth_ratio / 2.0)
            + 0.10 * (1.0 if spread < 8 else 0.5),
            0.0, 0.82,
        )
        if depth_ratio < 0.3:
            confidence *= 0.7
        return self.report(
            state, clamp(bias), confidence, evidence, warnings,
            meta={
                "imbalance": round(imbalance, 3),
                "depth_usdt": round(depth, 2),
                "spread_bps": round(spread, 2),
            },
        )


__all__ = ["WhaleAgent"]
