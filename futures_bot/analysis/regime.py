"""Market-regime detection and strategy suitability."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..models import Candle, clamp
from ..util import percentile
from .indicators import compute, snapshot, trend_score
from .structure import Structure


@dataclass
class Regime:
    label: str = "range"              # trend_up / trend_down / range / volatile / risk_off
    trend: str = "range"              # bullish / bearish / range
    trend_strength: float = 0.0       # 0..1
    volatility: str = "normal"        # low / normal / high / extreme
    liquidity: str = "normal"         # thin / normal / deep
    risk_state: str = "neutral"       # risk_on / neutral / risk_off
    atr_pct: float = 0.0
    adx: float = 0.0
    spread_bps: float = 0.0
    notes: list[str] = field(default_factory=list)
    hints: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label, "trend": self.trend,
            "trend_strength": round(self.trend_strength, 3),
            "volatility": self.volatility, "liquidity": self.liquidity,
            "risk_state": self.risk_state, "atr_pct": round(self.atr_pct, 3),
            "adx": round(self.adx, 1), "spread_bps": round(self.spread_bps, 2),
            "notes": self.notes[:6], "hints": sorted(self.hints),
        }


_HINTS = {
    "trend_up": {"trend", "momentum", "breakout", "pullback", "smc"},
    "trend_down": {"trend", "momentum", "breakout", "pullback", "smc"},
    "range": {"mean_reversion", "support_resistance", "liquidity_sweep", "reversal"},
    "volatile": {"breakout", "volatility", "momentum", "orderbook"},
}


def detect(
    candles: Sequence[Candle],
    structure: Structure,
    spread_bps: float,
    atr_pct: float,
    min_atr_pct: float = 0.12,
    max_atr_pct: float = 9.0,
    max_spread_bps: float = 18.0,
    news_risk: float = 0.0,
    fear_greed: int = 50,
    ind: dict | None = None,
) -> Regime:
    reg = Regime()
    if len(candles) < 30:
        reg.label = "range"
        reg.notes.append("short history")
        return reg

    ind = ind or compute(candles)
    snap = snapshot(ind)
    reg.atr_pct = float(atr_pct or snap.get("atr_pct") or 0.0)
    reg.adx = float(snap.get("adx14") or 0.0)
    reg.spread_bps = float(spread_bps or 0.0)

    # ---- volatility: current ATR vs its own recent distribution
    atr_series = [v for v in ind.get("atr_pct", []) if v is not None]
    if atr_series:
        hist = atr_series[-120:]
        p80 = percentile(hist, 0.80)
        p95 = percentile(hist, 0.95)
        p20 = percentile(hist, 0.20)
        if reg.atr_pct >= p95 and reg.atr_pct > max_atr_pct * 0.6:
            reg.volatility = "extreme"
        elif reg.atr_pct >= p80:
            reg.volatility = "high"
        elif reg.atr_pct <= p20:
            reg.volatility = "low"
        else:
            reg.volatility = "normal"
    if reg.atr_pct and reg.atr_pct < min_atr_pct:
        reg.volatility = "low"
    if reg.atr_pct and reg.atr_pct > max_atr_pct:
        reg.volatility = "extreme"

    # ---- liquidity
    if reg.spread_bps > max_spread_bps * 1.5:
        reg.liquidity = "thin"
    elif reg.spread_bps < max_spread_bps * 0.4:
        reg.liquidity = "deep"
    else:
        reg.liquidity = "normal"

    # ---- risk state from news + macro (extreme F&G alone is sentiment, not a news halt)
    if news_risk <= -0.45:
        reg.risk_state = "risk_off"
    elif news_risk >= 0.30 or fear_greed >= 80:
        reg.risk_state = "risk_on"
    else:
        reg.risk_state = "neutral"
    if fear_greed <= 15:
        reg.notes.append(f"extreme fear ({fear_greed})")

    # ---- trend
    ts = trend_score(ind, candles)
    ema_stack = snap.get("ema_stack")
    er = snap.get("er20")
    choppy = er is not None and er < 0.14 and reg.adx < 22
    if (
        not choppy
        and (
            (structure.trend == "bullish" and ema_stack == "bull" and reg.adx >= 20)
            or (structure.trend != "bearish" and ema_stack == "bull" and reg.adx >= 25 and ts >= 0.55)
        )
    ):
        reg.trend = "bullish"
        reg.trend_strength = clamp(0.45 + (reg.adx - 20) / 120 + ts * 0.2, 0.0, 1.0)
    elif (
        not choppy
        and (
            (structure.trend == "bearish" and ema_stack == "bear" and reg.adx >= 20)
            or (structure.trend != "bullish" and ema_stack == "bear" and reg.adx >= 25 and ts <= -0.55)
        )
    ):
        reg.trend = "bearish"
        reg.trend_strength = clamp(0.45 + (reg.adx - 20) / 120 + abs(ts) * 0.2, 0.0, 1.0)
    else:
        reg.trend = "range"
        reg.trend_strength = clamp(max(0.0, 1.0 - reg.adx / 40.0), 0.0, 1.0)

    if reg.trend == "bullish":
        reg.label = "trend_up"
    elif reg.trend == "bearish":
        reg.label = "trend_down"
    else:
        reg.label = "range"

    if reg.volatility in {"high", "extreme"} and reg.trend == "range":
        reg.label = "volatile"
    if choppy:
        reg.notes.append(f"choppy efficiency ({er:.2f})")
    if reg.risk_state == "risk_off" and news_risk <= -0.6:
        reg.label = "risk_off"

    reg.hints = set(_HINTS.get(reg.label, {"mean_reversion"}))
    if reg.volatility == "low":
        reg.hints.discard("breakout")
        reg.hints.add("volatility")
    if choppy:
        reg.hints.discard("breakout")
        reg.hints.discard("momentum")
    if reg.liquidity == "thin":
        reg.hints.discard("orderbook")

    reg.notes.append(f"ADX {reg.adx:.1f}")
    reg.notes.append(f"ATR {reg.atr_pct:.2f}%")
    reg.notes.append(f"spread {reg.spread_bps:.1f}bps")
    reg.notes.append(f"news risk {news_risk:+.2f}")
    return reg


def permits(reg: Regime, side: str) -> tuple[bool, str]:
    """Hard regime filter applied before sizing."""
    if reg.liquidity == "thin":
        return False, "order book too thin"
    if reg.volatility == "extreme":
        return False, "extreme volatility"
    if reg.risk_state == "risk_off":
        return False, "risk-off macro/news backdrop"
    if side == "LONG" and reg.label == "trend_down" and reg.trend_strength > 0.45:
        return False, "counter-trend long in a strong downtrend"
    if side == "SHORT" and reg.label == "trend_up" and reg.trend_strength > 0.45:
        return False, "counter-trend short in a strong uptrend"
    return True, ""


__all__ = ["Regime", "detect", "permits"]
