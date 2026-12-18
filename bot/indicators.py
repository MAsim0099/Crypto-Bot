"""Technical indicators, implemented in pure Python.

Every function returns a list aligned to the input length, padded with ``None``
until enough data is available.  This keeps the call sites simple:

    rsi_series = rsi(closes, 14)
    current_rsi = rsi_series[-1]

No numpy / pandas dependency, so the bot runs on a bare Python install.
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

from .models import Candle

Num = Optional[float]


# ---------------------------------------------------------------------------
# moving averages
# ---------------------------------------------------------------------------
def sma(values: Sequence[float], period: int) -> list[Num]:
    out: list[Num] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= period:
            running -= values[i - period]
        if i >= period - 1:
            out[i] = running / period
    return out


def ema(values: Sequence[float], period: int) -> list[Num]:
    out: list[Num] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def wilder_smooth(values: Sequence[float], period: int) -> list[Num]:
    """Wilder's smoothing (used by RSI / ATR / ADX)."""
    out: list[Num] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    prev = sum(values[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(values)):
        prev = (prev * (period - 1) + values[i]) / period
        out[i] = prev
    return out


def slope(values: Sequence[float], period: int = 5) -> list[Num]:
    """Simple normalised slope in % per bar."""
    out: list[Num] = [None] * len(values)
    for i in range(period, len(values)):
        base = values[i - period]
        if base:
            out[i] = (values[i] - base) / base / period * 100.0
    return out


# ---------------------------------------------------------------------------
# momentum
# ---------------------------------------------------------------------------
def rsi(values: Sequence[float], period: int = 14) -> list[Num]:
    out: list[Num] = [None] * len(values)
    if len(values) <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = values[i] - values[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period + 1, len(values)):
        delta = values[i] - values[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return out


def macd(
    values: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[list[Num], list[Num], list[Num]]:
    ema_fast = ema(values, fast)
    ema_slow = ema(values, slow)
    line: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            line[i] = ema_fast[i] - ema_slow[i]

    compact = [v for v in line if v is not None]
    sig_compact = ema(compact, signal)
    sig: list[Num] = [None] * len(values)
    j = 0
    for i, v in enumerate(line):
        if v is not None:
            if j < len(sig_compact):
                sig[i] = sig_compact[j]
            j += 1

    hist: list[Num] = [None] * len(values)
    for i in range(len(values)):
        if line[i] is not None and sig[i] is not None:
            hist[i] = line[i] - sig[i]
    return line, sig, hist


def roc(values: Sequence[float], period: int = 10) -> list[Num]:
    out: list[Num] = [None] * len(values)
    for i in range(period, len(values)):
        base = values[i - period]
        if base:
            out[i] = (values[i] - base) / base * 100.0
    return out


def stochastic(
    candles: Sequence[Candle], k_period: int = 14, d_period: int = 3
) -> tuple[list[Num], list[Num]]:
    n = len(candles)
    k: list[Num] = [None] * n
    for i in range(k_period - 1, n):
        window = candles[i - k_period + 1 : i + 1]
        hi = max(c.high for c in window)
        lo = min(c.low for c in window)
        if hi > lo:
            k[i] = (candles[i].close - lo) / (hi - lo) * 100.0
        else:
            k[i] = 50.0
    compact = [v for v in k if v is not None]
    d_compact = sma(compact, d_period)
    d: list[Num] = [None] * n
    j = 0
    for i, v in enumerate(k):
        if v is not None:
            if j < len(d_compact):
                d[i] = d_compact[j]
            j += 1
    return k, d


def cci(candles: Sequence[Candle], period: int = 20) -> list[Num]:
    n = len(candles)
    out: list[Num] = [None] * n
    tp = [(c.high + c.low + c.close) / 3.0 for c in candles]
    for i in range(period - 1, n):
        window = tp[i - period + 1 : i + 1]
        mean = sum(window) / period
        dev = sum(abs(x - mean) for x in window) / period
        if dev > 0:
            out[i] = (tp[i] - mean) / (0.015 * dev)
    return out


def williams_r(candles: Sequence[Candle], period: int = 14) -> list[Num]:
    n = len(candles)
    out: list[Num] = [None] * n
    for i in range(period - 1, n):
        window = candles[i - period + 1 : i + 1]
        hi = max(c.high for c in window)
        lo = min(c.low for c in window)
        if hi > lo:
            out[i] = -100.0 * (hi - candles[i].close) / (hi - lo)
    return out


# ---------------------------------------------------------------------------
# volatility
# ---------------------------------------------------------------------------
def true_range(candles: Sequence[Candle]) -> list[float]:
    if not candles:
        return []
    tr = [candles[0].high - candles[0].low]
    for i in range(1, len(candles)):
        c = candles[i]
        prev_close = candles[i - 1].close
        tr.append(max(c.high - c.low, abs(c.high - prev_close), abs(c.low - prev_close)))
    return tr


def atr(candles: Sequence[Candle], period: int = 14) -> list[Num]:
    tr = true_range(candles)
    return wilder_smooth(tr, period)


def bollinger(
    values: Sequence[float], period: int = 20, mult: float = 2.0
) -> tuple[list[Num], list[Num], list[Num], list[Num], list[Num]]:
    """Returns (middle, upper, lower, bandwidth_pct, percent_b)."""
    n = len(values)
    mid = sma(values, period)
    upper: list[Num] = [None] * n
    lower: list[Num] = [None] * n
    width: list[Num] = [None] * n
    pct_b: list[Num] = [None] * n
    for i in range(period - 1, n):
        window = values[i - period + 1 : i + 1]
        m = mid[i]
        if m is None:
            continue
        var = sum((x - m) ** 2 for x in window) / period
        sd = math.sqrt(var)
        up = m + mult * sd
        lo = m - mult * sd
        upper[i] = up
        lower[i] = lo
        width[i] = (up - lo) / m * 100.0 if m else None
        pct_b[i] = (values[i] - lo) / (up - lo) if up > lo else 0.5
    return mid, upper, lower, width, pct_b


def keltner(
    candles: Sequence[Candle], period: int = 20, mult: float = 2.0
) -> tuple[list[Num], list[Num], list[Num]]:
    closes = [c.close for c in candles]
    mid = ema(closes, period)
    a = atr(candles, period)
    upper: list[Num] = [None] * len(candles)
    lower: list[Num] = [None] * len(candles)
    for i in range(len(candles)):
        if mid[i] is not None and a[i] is not None:
            upper[i] = mid[i] + mult * a[i]
            lower[i] = mid[i] - mult * a[i]
    return mid, upper, lower


def realized_vol(values: Sequence[float], period: int = 20) -> list[Num]:
    """Standard deviation of log returns, in % per bar."""
    n = len(values)
    out: list[Num] = [None] * n
    rets: list[Num] = [None] * n
    for i in range(1, n):
        if values[i - 1] > 0 and values[i] > 0:
            rets[i] = math.log(values[i] / values[i - 1])
    for i in range(period, n):
        window = [r for r in rets[i - period + 1 : i + 1] if r is not None]
        if len(window) < period:
            continue
        mean = sum(window) / len(window)
        var = sum((r - mean) ** 2 for r in window) / len(window)
        out[i] = math.sqrt(var) * 100.0
    return out


def zscore(values: Sequence[float], period: int = 20) -> list[Num]:
    n = len(values)
    out: list[Num] = [None] * n
    for i in range(period - 1, n):
        window = values[i - period + 1 : i + 1]
        mean = sum(window) / period
        var = sum((x - mean) ** 2 for x in window) / period
        sd = math.sqrt(var)
        if sd > 0:
            out[i] = (values[i] - mean) / sd
    return out


# ---------------------------------------------------------------------------
# trend strength
# ---------------------------------------------------------------------------
def adx(
    candles: Sequence[Candle], period: int = 14
) -> tuple[list[Num], list[Num], list[Num]]:
    """Returns (adx, +DI, -DI)."""
    n = len(candles)
    adx_out: list[Num] = [None] * n
    pdi_out: list[Num] = [None] * n
    mdi_out: list[Num] = [None] * n
    if n < period * 2 + 1:
        return adx_out, pdi_out, mdi_out

    tr: list[float] = []
    pdm: list[float] = []
    ndm: list[float] = []
    for i in range(1, n):
        cur, prev = candles[i], candles[i - 1]
        up = cur.high - prev.high
        down = prev.low - cur.low
        pdm.append(up if (up > down and up > 0) else 0.0)
        ndm.append(down if (down > up and down > 0) else 0.0)
        tr.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))

    str_ = wilder_smooth(tr, period)
    spdm = wilder_smooth(pdm, period)
    sndm = wilder_smooth(ndm, period)

    dx: list[Num] = [None] * len(tr)
    for i in range(len(tr)):
        if str_[i] in (None, 0) or spdm[i] is None or sndm[i] is None:
            continue
        pdi = 100.0 * spdm[i] / str_[i]          # type: ignore[operator]
        mdi = 100.0 * sndm[i] / str_[i]          # type: ignore[operator]
        pdi_out[i + 1] = pdi
        mdi_out[i + 1] = mdi
        total = pdi + mdi
        dx[i] = 100.0 * abs(pdi - mdi) / total if total else 0.0

    compact = [v for v in dx if v is not None]
    adx_compact = wilder_smooth(compact, period)
    j = 0
    for i, v in enumerate(dx):
        if v is not None:
            if j < len(adx_compact):
                adx_out[i + 1] = adx_compact[j]
            j += 1
    return adx_out, pdi_out, mdi_out


def linreg(values: Sequence[float], period: int = 20) -> tuple[list[Num], list[Num]]:
    """Least squares slope (per bar) and R^2 (trend quality)."""
    n = len(values)
    slopes: list[Num] = [None] * n
    r2s: list[Num] = [None] * n
    if n < period:
        return slopes, r2s
    xs = list(range(period))
    mx = (period - 1) / 2.0
    sxx = sum((x - mx) ** 2 for x in xs)
    for i in range(period - 1, n):
        win = values[i - period + 1 : i + 1]
        my = sum(win) / period
        sxy = sum((xs[j] - mx) * (win[j] - my) for j in range(period))
        s = sxy / sxx if sxx else 0.0
        slopes[i] = s
        ss_tot = sum((y - my) ** 2 for y in win)
        if ss_tot > 1e-12:
            ss_res = sum((win[j] - (my + s * (xs[j] - mx))) ** 2 for j in range(period))
            r2s[i] = max(0.0, 1.0 - ss_res / ss_tot)
        else:
            r2s[i] = 0.0
    return slopes, r2s


def supertrend(
    candles: Sequence[Candle], period: int = 10, mult: float = 3.0
) -> tuple[list[Num], list[Num]]:
    """Returns (line, direction) where direction is +1 up / -1 down."""
    n = len(candles)
    a = atr(candles, period)
    line: list[Num] = [None] * n
    direction: list[Num] = [None] * n
    final_ub: list[Num] = [None] * n
    final_lb: list[Num] = [None] * n

    for i in range(n):
        if a[i] is None:
            continue
        hl2 = (candles[i].high + candles[i].low) / 2.0
        ub = hl2 + mult * a[i]        # type: ignore[operator]
        lb = hl2 - mult * a[i]        # type: ignore[operator]

        if i == 0 or final_ub[i - 1] is None:
            final_ub[i] = ub
            final_lb[i] = lb
            direction[i] = 1.0
            line[i] = lb
            continue

        prev_ub = final_ub[i - 1]
        prev_lb = final_lb[i - 1]
        prev_close = candles[i - 1].close

        final_ub[i] = ub if (ub < prev_ub or prev_close > prev_ub) else prev_ub  # type: ignore[operator]
        final_lb[i] = lb if (lb > prev_lb or prev_close < prev_lb) else prev_lb  # type: ignore[operator]

        if candles[i].close > prev_ub:      # type: ignore[operator]
            direction[i] = 1.0
        elif candles[i].close < prev_lb:    # type: ignore[operator]
            direction[i] = -1.0
        else:
            direction[i] = direction[i - 1]
        line[i] = final_lb[i] if direction[i] > 0 else final_ub[i]
    return line, direction


def donchian(
    candles: Sequence[Candle], period: int = 20
) -> tuple[list[Num], list[Num], list[Num]]:
    """Returns (upper, lower, middle) of the prior *period* bars (excludes current)."""
    n = len(candles)
    upper: list[Num] = [None] * n
    lower: list[Num] = [None] * n
    mid: list[Num] = [None] * n
    for i in range(period, n):
        window = candles[i - period : i]
        hi = max(c.high for c in window)
        lo = min(c.low for c in window)
        upper[i] = hi
        lower[i] = lo
        mid[i] = (hi + lo) / 2.0
    return upper, lower, mid


def chandelier_exit(
    candles: Sequence[Candle], period: int = 22, mult: float = 3.0
) -> list[Num]:
    n = len(candles)
    a = atr(candles, period)
    out: list[Num] = [None] * n
    for i in range(period, n):
        window = candles[i - period + 1 : i + 1]
        hi = max(c.high for c in window)
        if a[i] is not None:
            out[i] = hi - mult * a[i]   # type: ignore[operator]
    return out


# ---------------------------------------------------------------------------
# volume
# ---------------------------------------------------------------------------
def obv(candles: Sequence[Candle]) -> list[float]:
    out = [0.0] * len(candles)
    for i in range(1, len(candles)):
        if candles[i].close > candles[i - 1].close:
            out[i] = out[i - 1] + candles[i].volume
        elif candles[i].close < candles[i - 1].close:
            out[i] = out[i - 1] - candles[i].volume
        else:
            out[i] = out[i - 1]
    return out


def vwap(candles: Sequence[Candle], period: int = 20) -> list[Num]:
    n = len(candles)
    out: list[Num] = [None] * n
    for i in range(period - 1, n):
        window = candles[i - period + 1 : i + 1]
        pv = sum(((c.high + c.low + c.close) / 3.0) * c.volume for c in window)
        vol = sum(c.volume for c in window)
        if vol > 0:
            out[i] = pv / vol
    return out


def volume_ratio(candles: Sequence[Candle], period: int = 20) -> list[Num]:
    vols = [c.volume for c in candles]
    avg = sma(vols, period)
    out: list[Num] = [None] * len(candles)
    for i in range(len(candles)):
        if avg[i] not in (None, 0):
            out[i] = vols[i] / avg[i]    # type: ignore[operator]
    return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def percentile_rank(values: Sequence[Num], window: int = 100) -> Num:
    """Where does the latest value sit inside the recent window? 0..100."""
    clean = [v for v in values[-window:] if v is not None]
    if len(clean) < 10:
        return None
    latest = clean[-1]
    below = sum(1 for v in clean if v < latest)
    return 100.0 * below / len(clean)


def last_valid(series: Sequence[Num], offset: int = 0) -> Num:
    """Return the value *offset* bars back, skipping None."""
    idx = len(series) - 1 - offset
    while idx >= 0:
        if series[idx] is not None:
            return series[idx]
        idx -= 1
    return None
