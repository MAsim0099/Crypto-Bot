"""Configuration loading, defaults and validation."""
from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any

import yaml

try:  # optional, keeps the bot usable without python-dotenv
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    load_dotenv = None


DEFAULTS: dict[str, Any] = {
    "mode": "paper",
    "exchange": {
        "name": "mexc",
        "base_url": "https://api.mexc.com",
        "quote_asset": "USDT",
        "recv_window": 5000,
        "rate_limit_per_sec": 8,
        "request_timeout": 15,
    },
    "wallet": {"starting_balance": 1.0},
    "market": {
        "interval": "4h",
        "candle_limit": 300,
        "loop_seconds": 60,
        "symbols": ["BTCUSDT", "ETHUSDT"],
        "auto_scan": False,
        "scan_top_n": 12,
        "min_quote_volume_24h": 5_000_000,
    },
    "strategy": {
        "entry_score": 0.35,
        "exit_score": -0.10,
        "allow_short": False,
        "warmup_bars": 210,
        "htf_factor": 8,
        "weights": {
            "htf": 1.2,
            "trend": 1.0,
            "momentum": 0.9,
            "mean_reversion": 0.7,
            "breakout": 0.9,
            "volume": 0.6,
            "sentiment": 0.55,
        },
        "regime_weights": {},
        "high_vol_score_penalty": 0.12,
    },
    "risk": {
        "risk_per_trade_pct": 1.5,
        "max_positions": 3,
        "max_exposure_pct": 85,
        "max_position_pct": 40,
        "daily_loss_limit_pct": 5.0,
        "daily_profit_target_pct": 0.0,
        "max_trades_per_day": 30,
        "cooldown_minutes_after_loss": 15,
        "cooldown_minutes_after_exit": 5,
        "atr_stop_mult": 2.0,
        "take_profit_r": [1.0, 2.5, 4.0],
        "partial_exit_pct": [0.5, 0.3],
        "breakeven_after_r": 1.0,
        "trail_atr_mult": 3.0,
        "trail_after_r": 1.0,
        "profit_lock_giveback_pct": 50,
        "profit_lock_min_r": 2.0,
        "max_hold_bars": 240,
        "time_stop_min_r": 0.3,
        "min_notional": 0.1,
        "fee_pct": 0.1,
        "slippage_bps": 5,
    },
    "news": {
        "enabled": True,
        "refresh_minutes": 15,
        "max_age_hours": 12,
        "risk_off_threshold": -0.40,
        "risk_on_threshold": 0.30,
        "feeds": [],
    },
    "engine": {
        "state_dir": "state",
        "log_dir": "logs",
        "log_level": "INFO",
        "status_every_loops": 1,
    },
    "backtest": {
        "interval": "4h",
        "days": 180,
        "starting_balance": 100.0,
        "fee_pct": 0.1,
        "slippage_bps": 5,
    },
}

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into a copy of *base*."""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


class Config:
    """Thin, read-only-ish wrapper around the merged config dict."""

    def __init__(self, data: dict[str, Any], path: str | None = None):
        self.data = data
        self.path = path

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        cur = self.data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def __contains__(self, key: str) -> bool:
        return key in self.data

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)


def load_config(path: str | Path = "config.yaml") -> Config:
    """Load config.yaml, merge over defaults, expand ${ENV} references."""
    path = Path(path)
    if load_dotenv is not None:
        # .env next to the config file wins over nothing; existing env wins over .env
        load_dotenv(path.parent / ".env", override=False)

    user_data: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must contain a YAML mapping at the top level")
        user_data = loaded

    merged = _deep_merge(DEFAULTS, user_data)
    merged = _expand_env(merged)
    _validate(merged)
    return Config(merged, str(path))


def _validate(cfg: dict[str, Any]) -> None:
    mode = str(cfg.get("mode", "paper")).lower()
    if mode not in {"paper", "live", "backtest"}:
        raise ValueError("mode must be one of: paper, live, backtest")
    cfg["mode"] = mode

    if not cfg["market"]["symbols"]:
        raise ValueError("market.symbols must contain at least one symbol")

    tps = cfg["risk"]["take_profit_r"]
    if not tps or any(float(x) <= 0 for x in tps):
        raise ValueError("risk.take_profit_r must be a non-empty list of positive numbers")
    if list(tps) != sorted(tps):
        raise ValueError("risk.take_profit_r must be sorted ascending")

    parts = cfg["risk"]["partial_exit_pct"]
    if len(parts) > len(tps):
        raise ValueError("risk.partial_exit_pct cannot have more entries than take_profit_r")
    if any(not (0 < float(p) < 1) for p in parts):
        raise ValueError("risk.partial_exit_pct entries must be between 0 and 1")

    if float(cfg["risk"]["risk_per_trade_pct"]) <= 0:
        raise ValueError("risk.risk_per_trade_pct must be > 0")
    if int(cfg["risk"]["max_positions"]) < 1:
        raise ValueError("risk.max_positions must be >= 1")

    interval = str(cfg["market"]["interval"])
    valid_intervals = {"1m", "5m", "15m", "30m", "1h", "60m", "4h", "1d"}
    if interval not in valid_intervals:
        raise ValueError(f"market.interval must be one of {sorted(valid_intervals)}")

    limit = int(cfg["market"]["candle_limit"])
    if not (50 <= limit <= 1000):
        raise ValueError("market.candle_limit must be between 50 and 1000")


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default
