"""Market structure: swings, BOS, MSS, FVG, order blocks, sweeps.

Everything is computed from candles alone.  These are *descriptions* of price
behaviour, not predictions: the agents decide how much weight to give them and
the risk engine can always veto.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..models import Candle
from .indicators import compute


@dataclass
class Zone:
    direction: str              # bullish / bearish
    top: float
    bottom: float
    index: int
    kind: str = "fvg"           # fvg / order_block
    mitigated: bool = False

    @property
    def mid(self) -> float:
        return (self.top + self.bottom) / 2.0

    def contains(self, price: float) -> bool:
        return self.bottom <= price <= self.top

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction, "top": self.top, "bottom": self.bottom,
            "mid": self.mid, "index": self.index, "kind": self.kind,
            "mitigated": self.mitigated,
        }


@dataclass
class Structure:
    trend: str = "range"                  # bullish / bearish / range
    bias: float = 0.0                     # [-1, 1]
    bos: str = ""                         # bullish / bearish
    mss: str = ""                         # bullish / bearish
    sweep: str = ""                       # bullish / bearish
    premium_discount: float = 0.5         # 0 discount .. 1 premium
    zone_label: str = "equilibrium"
    support: float = 0.0
    resistance: float = 0.0
    range_high: float = 0.0
    range_low: float = 0.0
    swing_highs: list[tuple[int, float]] = field(default_factory=list)
    swing_lows: list[tuple[int, float]] = field(default_factory=list)
    fvgs: list[Zone] = field(default_factory=list)
    order_blocks: list[Zone] = field(default_factory=list)
    equal_highs: list[float] = field(default_factory=list)
    equal_lows: list[float] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trend": self.trend,
            "bias": round(self.bias, 3),
            "bos": self.bos,
            "mss": self.mss,
            "sweep": self.sweep,
            "premium_discount": round(self.premium_discount, 3),
            "zone_label": self.zone_label,
            "support": self.support,
            "resistance": self.resistance,
            "range_high": self.range_high,
            "range_low": self.range_low,
            "swing_highs": self.swing_highs[-4:],
            "swing_lows": self.swing_lows[-4:],
            "fvgs": [z.to_dict() for z in self.fvgs[-4:]],
            "order_blocks": [z.to_dict() for z in self.order_blocks[-3:]],
            "equal_highs": self.equal_highs[-3:],
            "equal_lows": self.equal_lows[-3:],
            "evidence": self.evidence[:8],
            "warnings": self.warnings[:4],
        }


def find_swings(candles: Sequence[Candle], k: int = 2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    n = len(candles)
    for i in range(k, n - k):
        h = candles[i].high
        l = candles[i].low
        if all(h >= candles[j].high for j in range(i - k, i + k + 1) if j != i):
            highs.append((i, h))
        if all(l <= candles[j].low for j in range(i - k, i + k + 1) if j != i):
            lows.append((i, l))
    return _dedupe(highs, keep_high=True), _dedupe(lows, keep_high=False)


def _dedupe(
    points: list[tuple[int, float]],
    window: int = 2,
    keep_high: bool = True,
) -> list[tuple[int, float]]:
    out: list[tuple[int, float]] = []
    for idx, price in points:
        if out and idx - out[-1][0] <= window:
            # keep the more extreme swing in the cluster
            if (keep_high and price > out[-1][1]) or (not keep_high and price < out[-1][1]):
                out[-1] = (idx, price)
            continue
        out.append((idx, price))
    return out


def _trend(highs: list[tuple[int, float]], lows: list[tuple[int, float]]) -> str:
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1][1] > highs[-2][1]
        hl = lows[-1][1] > lows[-2][1]
        lh = highs[-1][1] < highs[-2][1]
        ll = lows[-1][1] < lows[-2][1]
        if hh and hl:
            return "bullish"
        if lh and ll:
            return "bearish"
    return "range"


def _zones(candles: Sequence[Candle], atr: Sequence[Any], kind: str) -> list[Zone]:
    n = len(candles)
    zones: list[Zone] = []
    if kind == "fvg":
        start = max(2, n - 100)
        for i in range(start, n):
            c0, c2 = candles[i - 2], candles[i]
            if c2.low > c0.high:
                zone = Zone("bullish", c2.low, c0.high, i, "fvg")
                zone.mitigated = any(c.low <= zone.bottom for c in candles[i + 1:])
                if not zone.mitigated:
                    zones.append(zone)
            elif c2.high < c0.low:
                zone = Zone("bearish", c0.low, c2.high, i, "fvg")
                zone.mitigated = any(c.high >= zone.top for c in candles[i + 1:])
                if not zone.mitigated:
                    zones.append(zone)
        return zones[-8:]

    # order blocks: last opposite candle before a displacement candle
    start = max(5, n - 100)
    for i in range(start, n):
        a = atr[i] if i < len(atr) else None
        if not a:
            continue
        body = abs(candles[i].close - candles[i].open)
        if body < 1.5 * a:
            continue
        bullish = candles[i].close > candles[i].open
        for j in range(i - 1, max(-1, i - 6), -1):
            opposite = candles[j].close < candles[j].open if bullish else candles[j].close > candles[j].open
            if not opposite:
                continue
            zone = Zone(
                "bullish" if bullish else "bearish",
                candles[j].high, candles[j].low, j, "order_block",
            )
            after = candles[i + 1:]
            zone.mitigated = (
                any(c.close < zone.bottom for c in after) if bullish
                else any(c.close > zone.top for c in after)
            )
            if not zone.mitigated:
                zones.append(zone)
            break
    # de-duplicate overlapping zones from the same leg
    out: list[Zone] = []
    for zone in zones:
        if any(abs(zone.mid - other.mid) / max(zone.mid, 1e-9) < 0.0015 for other in out):
            continue
        out.append(zone)
    return out[-5:]


def _sweep(
    candles: Sequence[Candle],
    highs: list[tuple[int, float]],
    lows: list[tuple[int, float]],
    lookback: int = 4,
) -> str:
    n = len(candles)
    start = max(0, n - lookback)
    prior_highs = [p for i, p in highs if i < start][-4:]
    prior_lows = [p for i, p in lows if i < start][-4:]
    if not prior_highs and not prior_lows:
        return ""
    last_close = candles[-1].close
    result = ""
    for i in range(start, n):
        c = candles[i]
        later = candles[i + 1:]
        if prior_highs:
            for ref in reversed(prior_highs):
                if c.high > ref and c.close < ref:
                    invalidated = last_close > ref or any(x.close > c.high for x in later)
                    if not invalidated:
                        result = "bearish"   # grabbed buy-side liquidity and rejected
                    break
        if prior_lows:
            for ref in reversed(prior_lows):
                if c.low < ref and c.close > ref:
                    invalidated = last_close < ref or any(x.close < c.low for x in later)
                    if not invalidated:
                        result = "bullish"   # grabbed sell-side liquidity and reclaimed
                    break
    return result


def _equal_levels(swings: list[tuple[int, float]], price: float, side: str) -> list[float]:
    if len(swings) < 2 or price <= 0:
        return []
    tol = price * 0.0015
    out: list[float] = []
    for i in range(1, len(swings)):
        if abs(swings[i][1] - swings[i - 1][1]) <= tol:
            out.append(swings[i][1])
    return out[-4:]


def analyze(candles: Sequence[Candle], ind: dict[str, list] | None = None) -> Structure:
    """Analyse structure from candles.

    ``ind`` lets callers (the backtester) pass an indicator dict already
    computed for the same candles instead of recomputing every indicator on
    every bar.
    """
    st = Structure()
    if len(candles) < 20:
        st.warnings.append("not enough candles for structure")
        return st

    highs, lows = find_swings(candles)
    st.swing_highs, st.swing_lows = highs, lows
    st.trend = _trend(highs, lows)

    price = candles[-1].close
    n = len(candles)
    recent_highs = [p for i, p in highs if i < n - 2]
    recent_lows = [p for i, p in lows if i < n - 2]

    # ---- break of structure: a close beyond the most recent confirmed swing
    scan = min(5, n - 1)
    bos_highs = [p for i, p in highs if i < n - scan]
    bos_lows = [p for i, p in lows if i < n - scan]
    ref_high = bos_highs[-1] if bos_highs else (recent_highs[-1] if recent_highs else None)
    ref_low = bos_lows[-1] if bos_lows else (recent_lows[-1] if recent_lows else None)
    for i in range(n - scan, n):
        if ref_high is not None and candles[i].close > ref_high:
            st.bos = "bullish"
        if ref_low is not None and candles[i].close < ref_low:
            st.bos = "bearish"
    # Ensure a stale BOS doesn't linger if price has already closed back past the opposite swing.
    if st.bos == "bullish" and ref_low is not None and price < ref_low:
        st.bos = "bearish"
    elif st.bos == "bearish" and ref_high is not None and price > ref_high:
        st.bos = "bullish"

    if st.trend == "bearish" and st.bos == "bullish":
        st.mss = "bullish"
    elif st.trend == "bullish" and st.bos == "bearish":
        st.mss = "bearish"

    st.sweep = _sweep(candles, highs, lows)

    # ---- premium / discount inside the recent dealing range
    window = candles[-60:] if n >= 60 else candles
    st.range_high = max(c.high for c in window)
    st.range_low = min(c.low for c in window)
    span = st.range_high - st.range_low
    st.premium_discount = (price - st.range_low) / span if span > 0 else 0.5
    if st.premium_discount >= 0.7:
        st.zone_label = "premium"
    elif st.premium_discount <= 0.3:
        st.zone_label = "discount"
    else:
        st.zone_label = "equilibrium"

    # ---- nearest support / resistance from swings and the range
    below = [p for p in recent_lows if p < price]
    above = [p for p in recent_highs if p > price]
    st.support = max(below) if below else st.range_low
    st.resistance = min(above) if above else st.range_high

    ind = ind if ind is not None else compute(candles)
    atr = ind.get("atr14", [])
    st.fvgs = _zones(candles, atr, "fvg")
    st.order_blocks = _zones(candles, atr, "order_block")
    st.equal_highs = _equal_levels(highs, price, "high")
    st.equal_lows = _equal_levels(lows, price, "low")

    # ---- evidence + bias
    bias = 0.0
    if st.trend == "bullish":
        bias += 0.30
        st.evidence.append("higher highs and higher lows")
    elif st.trend == "bearish":
        bias -= 0.30
        st.evidence.append("lower highs and lower lows")
    if st.bos == "bullish":
        bias += 0.22
        st.evidence.append("bullish break of structure")
    elif st.bos == "bearish":
        bias -= 0.22
        st.evidence.append("bearish break of structure")
    if st.mss == "bullish":
        bias += 0.25
        st.evidence.append("bullish market-structure shift")
    elif st.mss == "bearish":
        bias -= 0.25
        st.evidence.append("bearish market-structure shift")

    if st.sweep == "bullish":
        bias += 0.18
        st.evidence.append("sell-side liquidity swept and reclaimed")
    elif st.sweep == "bearish":
        bias -= 0.18
        st.evidence.append("buy-side liquidity swept and rejected")

    # unmitigated zones near price act as magnets / reaction areas
    for zone in st.fvgs:
        if zone.contains(price):
            bias += 0.12 if zone.direction == "bullish" else -0.12
            st.evidence.append(f"price inside {zone.direction} fair-value gap")
            break
    for zone in st.order_blocks:
        if zone.contains(price):
            bias += 0.12 if zone.direction == "bullish" else -0.12
            st.evidence.append(f"price at {zone.direction} order block")
            break

    if st.zone_label == "discount":
        bias += 0.06
    elif st.zone_label == "premium":
        bias -= 0.06

    if st.equal_highs:
        st.evidence.append("equal highs above (liquidity pool)")
    if st.equal_lows:
        st.evidence.append("equal lows below (liquidity pool)")

    st.bias = max(-1.0, min(1.0, bias))
    if not st.evidence:
        st.warnings.append("no clear structure")
    return st


__all__ = ["Structure", "Zone", "analyze", "find_swings"]
