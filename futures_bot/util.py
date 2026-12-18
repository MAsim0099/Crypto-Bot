"""Shared helpers for the futures system."""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

# formatting helpers already proven in the spot bot
from bot.util import fmt_pct, fmt_usd, human_age, utc_day, utc_stamp

__all__ = [
    "fmt_usd", "fmt_pct", "human_age", "utc_day", "utc_stamp",
    "fmt_price", "interval_seconds", "interval_label", "floor_to", "ceil_to",
    "round_to", "pct_change", "clamp", "safe_div", "atomic_write_json",
    "read_json", "percentile", "mean", "stdev", "corr", "now_ms", "age_seconds",
]


def now_ms() -> int:
    return int(time.time() * 1000)


def age_seconds(ts_ms: int) -> float:
    if not ts_ms:
        return 0.0
    return max(0.0, (time.time() * 1000 - ts_ms) / 1000.0)


_INTERVAL_SECONDS = {
    "Min1": 60,
    "Min5": 300,
    "Min15": 900,
    "Min30": 1800,
    "Min60": 3600,
    "Hour4": 4 * 3600,
    "Hour8": 8 * 3600,
    "Day1": 86_400,
    "Week1": 7 * 86_400,
    "Month1": 30 * 86_400,
}

_INTERVAL_LABELS = {
    "Min1": "1m", "Min5": "5m", "Min15": "15m", "Min30": "30m",
    "Min60": "1h", "Hour4": "4h", "Hour8": "8h", "Day1": "1d",
    "Week1": "1w", "Month1": "1M",
}


def interval_seconds(interval: str) -> int:
    return _INTERVAL_SECONDS.get(str(interval), 60)


def interval_label(interval: str) -> str:
    return _INTERVAL_LABELS.get(str(interval), str(interval))


def fmt_price(value: float) -> str:
    if value is None or math.isnan(value):
        return "n/a"
    value = float(value)
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:,.4f}"
    if value >= 0.01:
        return f"{value:.6f}"
    return f"{value:.8f}"


def floor_to(value: float, decimals: int) -> float:
    if decimals < 0:
        decimals = 0
    factor = 10 ** decimals
    return math.floor(value * factor + 1e-12) / factor


def ceil_to(value: float, decimals: int) -> float:
    if decimals < 0:
        decimals = 0
    factor = 10 ** decimals
    return math.ceil(value * factor - 1e-12) / factor


def round_to(value: float, decimals: int) -> float:
    if decimals < 0:
        decimals = 0
    return round(value, decimals)


def pct_change(new: float, old: float) -> float:
    if old == 0:
        return 0.0
    return (new - old) / abs(old) * 100.0


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    if b == 0 or math.isnan(b) or math.isinf(b):
        return default
    return a / b


def atomic_write_json(path: str | Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def read_json(path: str | Path, default: Any = None) -> Any:
    path = Path(path)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def mean(values: Iterable[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else 0.0


def stdev(values: Iterable[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    if len(vals) < 2:
        return 0.0
    m = sum(vals) / len(vals)
    var = sum((v - m) ** 2 for v in vals) / (len(vals) - 1)
    return math.sqrt(max(0.0, var))


def percentile(values: Iterable[float], q: float) -> float:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    q = max(0.0, min(1.0, q))
    idx = q * (len(vals) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (idx - lo)


def corr(a: Iterable[float], b: Iterable[float]) -> float:
    xs = list(a)
    ys = list(b)
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    xs, ys = xs[-n:], ys[-n:]
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return 0.0
    return cov / math.sqrt(vx * vy)
