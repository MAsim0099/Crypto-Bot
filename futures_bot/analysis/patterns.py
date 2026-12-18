"""Candlestick pattern detection on the last few bars."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..models import Candle


@dataclass
class Pattern:
    name: str
    direction: str          # bullish / bearish / neutral
    strength: float         # 0..1
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "direction": self.direction,
                "strength": self.strength, "note": self.note}


def _body(c: Candle) -> float:
    return abs(c.close - c.open)


def _range(c: Candle) -> float:
    return max(0.0, c.high - c.low)


def _upper(c: Candle) -> float:
    return c.high - max(c.open, c.close)


def _lower(c: Candle) -> float:
    return min(c.open, c.close) - c.low


def _bull(c: Candle) -> bool:
    return c.close > c.open


def _bear(c: Candle) -> bool:
    return c.close < c.open


def detect(candles: Sequence[Candle]) -> list[Pattern]:
    out: list[Pattern] = []
    n = len(candles)
    if n < 3:
        return out
    c0, c1, c2 = candles[-3], candles[-2], candles[-1]
    r2, b2 = _range(c2), _body(c2)
    if r2 <= 0:
        return out

    # doji / indecision
    if b2 <= 0.10 * r2:
        out.append(Pattern("doji", "neutral", 0.3, "indecision"))

    # hammer / shooting star
    if b2 > 0 and _lower(c2) >= 2 * b2 and _upper(c2) <= 0.25 * r2:
        out.append(Pattern("hammer", "bullish", 0.6, "long lower rejection"))
    if b2 > 0 and _upper(c2) >= 2 * b2 and _lower(c2) <= 0.25 * r2:
        out.append(Pattern("shooting_star", "bearish", 0.6, "long upper rejection"))

    # marubozu-like momentum candle
    if b2 >= 0.85 * r2:
        out.append(Pattern(
            "marubozu", "bullish" if _bull(c2) else "bearish", 0.55,
            "little wick, strong close",
        ))

    # engulfing
    if _bear(c1) and _bull(c2) and c2.close >= c1.open and c2.open <= c1.close and b2 > _body(c1):
        out.append(Pattern("bullish_engulfing", "bullish", 0.7, "buyers absorbed sellers"))
    if _bull(c1) and _bear(c2) and c2.close <= c1.open and c2.open >= c1.close and b2 > _body(c1):
        out.append(Pattern("bearish_engulfing", "bearish", 0.7, "sellers absorbed buyers"))

    # harami
    if _bear(c1) and _bull(c2) and c2.open > c1.close and c2.close < c1.open:
        out.append(Pattern("bullish_harami", "bullish", 0.45, "inside reversal"))
    if _bull(c1) and _bear(c2) and c2.open < c1.close and c2.close > c1.open:
        out.append(Pattern("bearish_harami", "bearish", 0.45, "inside reversal"))

    # inside / outside bars
    if c2.high <= c1.high and c2.low >= c1.low:
        out.append(Pattern("inside_bar", "neutral", 0.25, "compression"))
    if c2.high >= c1.high and c2.low <= c1.low:
        out.append(Pattern(
            "outside_bar", "bullish" if _bull(c2) else "bearish", 0.4,
            "range expansion",
        ))

    # three-candle stars
    if _bear(c0) and _body(c1) <= 0.3 * _body(c0) and _bull(c2) and c2.close > (c0.open + c0.close) / 2:
        out.append(Pattern("morning_star", "bullish", 0.75, "three-bar reversal"))
    if _bull(c0) and _body(c1) <= 0.3 * _body(c0) and _bear(c2) and c2.close < (c0.open + c0.close) / 2:
        out.append(Pattern("evening_star", "bearish", 0.75, "three-bar reversal"))

    # three soldiers / crows
    if all(_bull(c) for c in (c0, c1, c2)) and c1.close > c0.close > c0.open and c2.close > c1.close:
        out.append(Pattern("three_white_soldiers", "bullish", 0.7, "persistent buying"))
    if all(_bear(c) for c in (c0, c1, c2)) and c1.close < c0.close < c0.open and c2.close < c1.close:
        out.append(Pattern("three_black_crows", "bearish", 0.7, "persistent selling"))

    # tweezers (equal lows/highs across two bars)
    tol = c2.close * 0.0004
    if abs(c1.low - c2.low) <= tol and _bull(c1) and _bull(c2):
        out.append(Pattern("tweezer_bottom", "bullish", 0.5, "double rejection"))
    if abs(c1.high - c2.high) <= tol and _bear(c1) and _bear(c2):
        out.append(Pattern("tweezer_top", "bearish", 0.5, "double rejection"))

    # keep the strongest, non-duplicated signals
    seen: set[str] = set()
    unique: list[Pattern] = []
    for pattern in sorted(out, key=lambda p: p.strength, reverse=True):
        if pattern.name in seen:
            continue
        seen.add(pattern.name)
        unique.append(pattern)
    return unique[:6]


def bias(patterns: Sequence[Pattern]) -> float:
    total = 0.0
    for pattern in patterns:
        sign = 1 if pattern.direction == "bullish" else -1 if pattern.direction == "bearish" else 0
        total += sign * pattern.strength
    return max(-1.0, min(1.0, total / 2.0))


__all__ = ["Pattern", "detect", "bias"]
