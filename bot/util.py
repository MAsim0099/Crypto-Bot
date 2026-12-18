"""Small shared helpers."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone


def utc_day(ts_ms: int | None = None) -> str:
    ts = (ts_ms / 1000) if ts_ms else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_stamp(ts_ms: int | None = None) -> str:
    ts = (ts_ms / 1000) if ts_ms else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def fmt_usd(value: float) -> str:
    if value is None or math.isnan(value):
        return "n/a"
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_000_000:
        return f"{sign}${value/1_000_000:.2f}M"
    if value >= 10_000:
        return f"{sign}${value/1000:.1f}k"
    if value >= 100:
        return f"{sign}${value:.2f}"
    if value >= 1:
        return f"{sign}${value:.3f}"
    return f"{sign}${value:.5f}"


def fmt_pct(value: float) -> str:
    return f"{value:+.2f}%"


def round_step(value: float, decimals: int) -> float:
    if decimals < 0:
        decimals = 0
    factor = 10 ** decimals
    return math.floor(value * factor) / factor


def age_hours(ts_ms: int) -> float:
    return max(0.0, (time.time() * 1000 - ts_ms) / 3_600_000)


def human_age(ts_ms: int) -> str:
    seconds = max(0, int(time.time() - ts_ms / 1000))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d"


def bar(value: float, width: int = 10) -> str:
    """Tiny ASCII progress bar for scores in [-1, 1]."""
    filled = int(round(abs(value) * width))
    filled = max(0, min(width, filled))
    if value >= 0:
        return "." * (width - filled) + "#" * filled
    return "#" * filled + "." * (width - filled)
