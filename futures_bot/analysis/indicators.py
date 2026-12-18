"""Futures technical-analysis engine.

Wraps the hand-written indicators already proven in the spot bot and adds the
derived series the agents and strategies consume.  Every function is pure and
operates on ``futures_bot.models.Candle`` (duck-typed with the spot Candle),
so it is trivially testable without network access.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Optional, Sequence

import bot.indicators as ta

from ..models import Candle


def _last(series: Optional[Sequence[Any]], default: Any = None) -> Any:
    if not series:
        return default
    value = series[-1]
    return value if value is not None else default


def _pct(a: float, b: float) -> float:
    return (a - b) / b * 100.0 if b else 0.0


def compute(candles: Sequence[Candle]) -> dict[str, list]:
    """Return every indicator series used by the system.

    The returned mapping is intentionally flat (``rsi14``, ``ema21`` ...), so
    strategies and agents can ask for exactly what they need and tests can
    check individual series.
    """
    n = len(candles)
    if n < 5:
        return {}
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    vols = [c.volume for c in candles]

    out: dict[str, list] = {
        "close": closes,
        "high": highs,
        "low": lows,
        "volume": vols,
        "sma20": ta.sma(closes, 20),
        "sma50": ta.sma(closes, 50),
        "sma200": ta.sma(closes, 200),
        "ema9": ta.ema(closes, 9),
        "ema21": ta.ema(closes, 21),
        "ema50": ta.ema(closes, 50),
        "ema200": ta.ema(closes, 200),
        "rsi14": ta.rsi(closes, 14),
        "rsi7": ta.rsi(closes, 7),
        "atr14": ta.atr(candles, 14),
        "obv": ta.obv(candles),
        "roc10": ta.roc(closes, 10),
        "zscore20": ta.zscore(closes, 20),
        "slope20": ta.slope(closes, 20),
        "realized_vol20": ta.realized_vol(closes, 20),
    }

    macd, signal, hist = ta.macd(closes, 12, 26, 9)
    out.update({"macd": macd, "macd_signal": signal, "macd_hist": hist})

    mid, upper, lower, width, pct_b = ta.bollinger(closes, 20, 2.0)
    out.update({
        "bb_mid": mid, "bb_upper": upper, "bb_lower": lower,
        "bb_width": width, "bb_pct_b": pct_b,
    })

    adx, plus_di, minus_di = ta.adx(candles, 14)
    out.update({"adx14": adx, "plus_di": plus_di, "minus_di": minus_di})

    stoch_k, stoch_d = ta.stochastic(candles, 14, 3)
    out.update({"stoch_k": stoch_k, "stoch_d": stoch_d})

    st_line, st_dir = ta.supertrend(candles, 10, 3.0)
    out.update({"supertrend": st_line, "supertrend_dir": st_dir})

    dc_upper, dc_mid, dc_lower = ta.donchian(candles, 20)
    out.update({"dc_upper": dc_upper, "dc_mid": dc_mid, "dc_lower": dc_lower})

    out["vwap20"] = ta.vwap(candles, 20)
    out["cci20"] = ta.cci(candles, 20)
    out["williams_r"] = ta.williams_r(candles, 14)

    vol_ma = ta.sma(vols, 20)
    out["vol_ma20"] = vol_ma
    out["volume_ratio"] = [
        (v / m if m and m > 0 else None) for v, m in zip(vols, vol_ma)
    ]

    out["er20"] = efficiency_ratio(closes, 20)

    # ATR as a percentage of price: comparable across symbols and timeframes
    out["atr_pct"] = [
        (a / c * 100.0 if a is not None and c else None)
        for a, c in zip(out["atr14"], closes)
    ]

    return out


def efficiency_ratio(closes: Sequence[float], period: int = 20) -> list[Optional[float]]:
    """Kaufman Efficiency Ratio in [0, 1]: 1 = smooth trend, ~0 = pure chop."""
    n = len(closes)
    out: list[Optional[float]] = [None] * n
    if n <= period:
        return out
    diffs = [abs(closes[i] - closes[i - 1]) for i in range(1, n)]
    for i in range(period, n):
        net = abs(closes[i] - closes[i - period])
        noise = sum(diffs[i - period: i])
        out[i] = net / noise if noise > 1e-12 else 0.0
    return out


def snapshot(ind: dict[str, list]) -> dict[str, Any]:
    """Last value of each indicator plus a few derived readings."""
    if not ind:
        return {}
    keys = [
        "close", "rsi14", "rsi7", "macd", "macd_signal", "macd_hist",
        "ema9", "ema21", "ema50", "ema200", "sma20", "sma50", "sma200",
        "atr14", "atr_pct", "adx14", "plus_di", "minus_di",
        "bb_mid", "bb_upper", "bb_lower", "bb_width", "bb_pct_b",
        "vwap20", "stoch_k", "stoch_d", "supertrend", "supertrend_dir",
        "dc_upper", "dc_mid", "dc_lower", "volume_ratio", "er20", "roc10",
        "zscore20", "realized_vol20", "cci20", "williams_r", "slope20",
    ]
    snap = {key: _last(ind.get(key)) for key in keys}
    snap["ema_stack"] = _ema_stack(snap)
    return snap


def _ema_stack(snap: dict[str, Any]) -> str:
    e9, e21, e50, e200 = (snap.get(k) for k in ("ema9", "ema21", "ema50", "ema200"))
    vals = [v for v in (e9, e21, e50, e200) if v]
    if len(vals) < 3:
        return "unknown"
    if e9 and e21 and e50 and e9 > e21 > e50 and (not e200 or e50 > e200):
        return "bull"
    if e9 and e21 and e50 and e9 < e21 < e50 and (not e200 or e50 < e200):
        return "bear"
    return "mixed"


def crossover(series_a: Sequence[Any], series_b: Sequence[Any]) -> int:
    """+1 bullish cross on the last bar, -1 bearish, 0 none."""
    if not series_a or not series_b or len(series_a) < 2 or len(series_b) < 2:
        return 0
    a0, a1 = series_a[-1], series_a[-2]
    b0, b1 = series_b[-1], series_b[-2]
    if None in (a0, a1, b0, b1):
        return 0
    if a1 <= b1 and a0 > b0:
        return 1
    if a1 >= b1 and a0 < b0:
        return -1
    return 0


def rsi_divergence(candles: Sequence[Candle], rsi: Sequence[Any], lookback: int = 30) -> str:
    """Simple price/RSI divergence over swing extremes.

    Returns ``"bullish"`` (price lower low, RSI higher low), ``"bearish"``
    (price higher high, RSI lower high) or ``""``.
    """
    n = min(len(candles), len(rsi), lookback)
    if n < 10:
        return ""
    window = list(range(len(candles) - n, len(candles)))
    valid = [i for i in window if rsi[i] is not None]
    if len(valid) < 8:
        return ""
    half = len(valid) // 2
    first, second = valid[:half], valid[half:]
    low1_i = min(first, key=lambda i: candles[i].low)
    low2_i = min(second, key=lambda i: candles[i].low)
    high1_i = max(first, key=lambda i: candles[i].high)
    high2_i = max(second, key=lambda i: candles[i].high)
    if candles[low2_i].low < candles[low1_i].low and rsi[low2_i] > rsi[low1_i]:
        return "bullish"
    if candles[high2_i].high > candles[high1_i].high and rsi[high2_i] < rsi[high1_i]:
        return "bearish"
    return ""


def trend_score(ind: dict[str, list], candles: Sequence[Candle]) -> float:
    """Composite trend score in [-1, 1] from EMA stack, ADX, slope, MACD."""
    snap = snapshot(ind)
    price = snap.get("close") or 0.0
    if not price:
        return 0.0
    score = 0.0
    stack = snap.get("ema_stack")
    if stack == "bull":
        score += 0.45
    elif stack == "bear":
        score -= 0.45
    e21 = snap.get("ema21")
    if e21:
        score += 0.15 if price > e21 else -0.15
    e50 = snap.get("ema50")
    if e50:
        score += 0.10 if price > e50 else -0.10
    hist = snap.get("macd_hist")
    if hist is not None:
        score += 0.12 if hist > 0 else -0.12
    adx = snap.get("adx14") or 0.0
    slope = snap.get("slope20") or 0.0
    if adx >= 20 and abs(slope) > 0:
        direction = 1 if slope > 0 else -1
        score += direction * min(0.18, (adx - 20) / 100.0)
    return max(-1.0, min(1.0, score))


def momentum_score(ind: dict[str, list]) -> float:
    snap = snapshot(ind)
    score = 0.0
    rsi = snap.get("rsi14")
    if rsi is not None:
        score += max(-0.35, min(0.35, (rsi - 50) / 50.0 * 0.35))
    hist = snap.get("macd_hist")
    if hist is not None:
        score += 0.25 if hist > 0 else -0.25
    roc = snap.get("roc10")
    if roc is not None:
        score += max(-0.25, min(0.25, roc / 5.0 * 0.25))
    ratio = snap.get("volume_ratio")
    if ratio and ratio > 1.3:
        direction = 1 if (snap.get("close") or 0) >= (snap.get("ema21") or 0) else -1
        score += direction * 0.15
    return max(-1.0, min(1.0, score))


__all__ = [
    "compute", "snapshot", "crossover", "rsi_divergence",
    "trend_score", "momentum_score", "efficiency_ratio",
]
