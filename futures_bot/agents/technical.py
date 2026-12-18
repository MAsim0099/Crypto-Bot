"""Technical-analysis agent."""
from __future__ import annotations

from ..analysis import indicators
from ..models import AgentReport, MarketState, clamp
from .base import Agent, agreement


class TechnicalAgent(Agent):
    name = "technical"

    def analyze(self, state: MarketState) -> AgentReport:
        ind = state.ind or {}
        snap = indicators.snapshot(ind)
        if not snap or len(ind.get("close", [])) < 60:
            return self.report(state, 0.0, 0.15, warnings=["not enough history"])

        evidence: list[str] = []
        warnings: list[str] = []
        parts: list[tuple[float, float]] = []

        stack = snap.get("ema_stack")
        if stack == "bull":
            parts.append((1.0, 0.30))
            evidence.append("EMA 9>21>50>200 bullish stack")
        elif stack == "bear":
            parts.append((-1.0, 0.30))
            evidence.append("EMA 9<21<50<200 bearish stack")
        else:
            e9 = snap.get("ema9")
            e21_tmp = snap.get("ema21")
            if e9 and e21_tmp:
                parts.append((0.35 if e9 > e21_tmp else -0.35, 0.12))
            warnings.append("moving averages are tangled")

        price = snap.get("close") or 0.0
        e21 = snap.get("ema21")
        if e21:
            parts.append((0.75 if price > e21 else -0.75, 0.14))
            evidence.append(f"price {'above' if price > e21 else 'below'} EMA21")
        e50 = snap.get("ema50")
        if e50:
            parts.append((0.75 if price > e50 else -0.75, 0.10))
            evidence.append(f"price {'above' if price > e50 else 'below'} EMA50")

        hist = snap.get("macd_hist")
        atr_pct = float(snap.get("atr_pct") or 0.0)
        if hist is not None:
            if price > 0 and atr_pct > 0:
                scale = max(price * (atr_pct / 100.0) * 0.25, 1e-12)
                hist_val = clamp(hist / scale)
            else:
                hist_val = 0.7 if hist > 0 else -0.7
            parts.append((hist_val, 0.18))
            evidence.append(f"MACD histogram {'positive' if hist > 0 else 'negative'}")
        cross = indicators.crossover(ind.get("macd", []), ind.get("macd_signal", []))
        if cross:
            parts.append((1.0 * cross, 0.14))
            evidence.append("MACD bullish cross" if cross > 0 else "MACD bearish cross")

        rsi = snap.get("rsi14")
        if rsi is not None:
            rsi_val = clamp((rsi - 50.0) / 22.0)
            if rsi >= 74:
                rsi_val *= 0.4
                warnings.append(f"RSI overbought ({rsi:.1f})")
            elif rsi <= 26:
                rsi_val *= 0.4
                warnings.append(f"RSI oversold ({rsi:.1f})")
            else:
                evidence.append(f"RSI {rsi:.1f}")
            parts.append((rsi_val, 0.16))

        pct_b = snap.get("bb_pct_b")
        if pct_b is not None:
            if pct_b > 1.0:
                parts.append((-0.35, 0.06))
                warnings.append("price above upper Bollinger band")
            elif pct_b < 0.0:
                parts.append((0.35, 0.06))
                warnings.append("price below lower Bollinger band")

        adx = snap.get("adx14") or 0.0
        di_plus, di_minus = snap.get("plus_di"), snap.get("minus_di")
        if di_plus and di_minus:
            direction = 1 if di_plus > di_minus else -1
            parts.append((direction * clamp(adx / 35.0, 0.25, 1.0), 0.14))
            evidence.append(f"DI{'+' if direction > 0 else '-'} leads (ADX {adx:.1f})")

        ratio = snap.get("volume_ratio")
        if ratio is not None and ratio > 1.4:
            direction = 1 if price >= (e21 or price) else -1
            parts.append((direction * clamp((ratio - 1.0) / 1.2, 0.3, 1.0), 0.12))
            evidence.append(f"volume {ratio:.1f}x average confirms move")

        st_dir = snap.get("supertrend_dir")
        if st_dir:
            parts.append((0.85 if st_dir > 0 else -0.85, 0.12))
            evidence.append(f"Supertrend {'up' if st_dir > 0 else 'down'}")

        htf_trend = state.extra.get("htf_trend")
        if htf_trend is not None and abs(float(htf_trend)) > 0.05:
            parts.append((clamp(float(htf_trend)), 0.18))
            evidence.append(f"HTF trend {float(htf_trend):+.2f}")

        patterns = state.extra.get("pattern_bias")
        if patterns:
            parts.append((clamp(float(patterns)), 0.10))
            names = state.extra.get("pattern_names") or []
            if names:
                evidence.append("patterns: " + ", ".join(names[:3]))

        if not parts:
            return self.report(state, 0.0, 0.2, warnings=["no technical signal"])

        total_w = sum(w for _, w in parts)
        bias = sum(v * w for v, w in parts) / total_w if total_w else 0.0
        agreement_score = agreement([v for v, _ in parts])
        coverage = min(1.0, len(parts) / 8.0)
        confidence = clamp(
            0.30 + 0.30 * agreement_score + 0.20 * coverage + 0.10 * min(1.0, adx / 40.0),
            0.0, 0.95,
        )
        if adx < 15:
            warnings.append("weak trend (ADX<15)")
            confidence *= 0.85
        return self.report(
            state, clamp(bias), confidence, evidence, warnings,
            meta={"adx": adx, "rsi": rsi, "ema_stack": stack},
        )


__all__ = ["TechnicalAgent"]
