"""Configuration loading, defaults, validation and runtime overrides."""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

try:  # optional dependency, same behaviour as the spot bot
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    load_dotenv = None


DEFAULTS: dict[str, Any] = {
    "mode": "live",
    "exchange": {
        "name": "mexc_futures",
        "base_url": "https://contract.mexc.com",
        "ws_url": "wss://contract.mexc.com/edge",
        "quote_asset": "USDT",
        "settle_coin": "USDT",
        "recv_window": 5000,
        "timeout": 15,
        "rate_limit_per_sec": 8,
        "fill_timeout_sec": 12,
        "max_retries": 2,
        "position_mode": "hedge",  # hedge (1) or oneway (2)
        "order_type": "ioc",       # ioc (limit) or market
        "exit_slippage_bps": 100,  # close-order price collar
        "exit_retry_slippage_bps": 300,  # wider collar on IOC_CANCEL retry
        "manage_position_mode": True,
        "attach_stop_loss": True,  # exchange-side disaster stop if the manager process stops
        "disaster_stop_mult": 1.5,  # ... placed this many stop distances away
    },
    "market": {
        "quote": "USDT",
        "scan_all": True,
        # tokenised equities / indices trade on exchange hours and have gaps:
        # exclude them by default, keep the crypto perpetuals.
        "exclude_base_keywords": ["STOCK", "XAU", "XAG"],
        "exclude_symbols": [],
        "min_volume_24h_usdt": 2_000_000,
        "min_open_interest_usdt": 50_000,
        "max_spread_bps": 18,
        "min_atr_pct": 0.12,
        "max_atr_pct": 9.0,
        "min_price": 0.0,
        "top_n": 60,
        "deep_n": 24,
        "candle_limit": 400,
        "primary_interval": "Min5",
        "htf_interval": "Min15",
        "fast_interval": "Min1",
        "loop_seconds": 3,
        "scan_every_seconds": 45,
        "kline_cache_seconds": 2,
        "max_contracts": 0,  # 0 = every eligible contract
    },
    "strategy": {
        "entry_score": 0.42,
        "exit_score": 0.02,
        "min_history_bars": 120,
        "min_reward_risk": 1.7,
        "atr_stop_mult": 1.8,
        "min_stop_pct": 0.30,
        "max_stop_pct": 1.30,
        "take_profit_r": 1.8,
        "trailing_atr_mult": 1.5,
        "trail_after_r": 0.75,
        "breakeven_after_r": 0.75,
        "profit_lock_min_r": 1.0,
        "profit_lock_giveback": 0.35,
        "trailing_take_profit": True,
        "target_trail_after_r": 1.0,
        "max_hold_bars": 144,
        "allow_long": True,
        "allow_short": True,
        "disabled_strategy_sides": ["liquidity_sweep:LONG", "trend_pullback:SHORT"],
        "conflict_penalty": 0.12,
        "news_veto_threshold": -0.55,
        "min_agent_confidence": 0.65,
    },
    "risk": {
        "risk_per_trade_pct": 0.5,
        "max_positions": 10,
        "max_exposure_pct": 250.0,
        "max_margin_pct": 30.0,
        "daily_loss_limit_pct": 20.0,
        "max_drawdown_pct": 70.0,
        "consecutive_loss_limit": 3,
        "same_setup_loss_limit": 1,
        "cooldown_minutes_after_loss": 30,
        "cooldown_minutes_after_exit": 1,
        "max_trades_per_day": 0,  # 0 = unlimited
        "leverage_mode": "max",  # max | fixed | cap (still capped by liquidation-safe leverage)
        "fixed_leverage": 3,
        "leverage_cap": 5,
        "margin_mode": "cross",
        "liquidation_buffer": 0.45,
        "min_liquidation_distance_pct": 0.75,
        "min_contract_risk_tolerance": 1.25,
        "slippage_bps": 3,
        "fee_pct_fallback": 0.02,  # per side, percent (used if contract data absent)
        "min_fee_multiple": 2.2,
        "max_funding_rate": 0.003,
        "max_positions_per_base": 1,
        "max_symbol_exposure_pct": 250.0,
        "allow_opposite_positions": False,
        "min_free_margin_pct": 35.0,
    },
    "news": {
        "enabled": True,
        "refresh_minutes": 10,
        "max_age_hours": 12,
        "feeds": [
            "https://www.coindesk.com/arc/outboundfeeds/rss/",
            "https://cointelegraph.com/rss",
            "https://decrypt.co/feed",
            "https://cryptoslate.com/feed/",
            "https://news.google.com/rss/search?q=crypto+market+when:1d&hl=en-US&gl=US&ceid=US:en",
        ],
        "macro_feeds": [
            "https://www.federalreserve.gov/feeds/press_all.xml",
            "https://feeds.bbci.co.uk/news/world/rss.xml",
            "https://www.aljazeera.com/xml/rss/all.xml",
            "https://news.google.com/rss/search?q=geopolitics+markets+when:1d&hl=en-US&gl=US&ceid=US:en",
        ],
        "fear_greed_url": "https://api.alternative.me/fng/?limit=1",
        "dxy_url": "https://stooq.com/q/d/l/?s=dx.f&i=d",
        "yields_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10",
        "risk_off_threshold": -0.45,
        "risk_on_threshold": 0.30,
        "max_headlines": 120,
        "timeout_seconds": 12,
    },
    "agents": {
        "min_confidence": 0.52,
        "weights": {
            "technical": 0.28,
            "structure": 0.22,
            "futures": 0.14,
            "whale": 0.12,
            "news": 0.10,
            "sentiment": 0.06,
            "fundamental": 0.08,
        },
        "news_weight_cap": 0.18,
        "stale_data_penalty": 0.25,
        "require_structure_alignment": True,
    },
    "dashboard": {
        "host": "127.0.0.1",
        "port": 8080,
        "refresh_seconds": 3,
        "debug": False,
    },
    "telegram": {
        "enabled": False,
        "notify_entries": True,
        "notify_exits": True,
        "notify_errors": True,
        "notify_risk": True,
        "notify_daily": True,
    },
    "engine": {
        "state_dir": "futures_state",
        "db_path": "futures_state/futures.db",
        "log_dir": "futures_logs",
        "log_level": "INFO",
        "control_path": "futures_state/control.json",
        "reconcile_seconds": 10,
        "status_every_loops": 20,
        "starting_balance": 1.0,
        "equity_record_seconds": 60,
    },
    "backtest": {
        "days": 30,
        "balance": 1.0,
        "interval": "Min5",
        "fee_pct": 0.02,
        "slippage_bps": 3,
        "funding_rate": 0.0001,
        "funding_hours": 8,
        "walk_forward_splits": 3,
    },
    "backtest_gate": {
        "enabled": True,
        "bars": 8640,
        "cache_minutes": 10,
        "min_trades": 25,
        "min_win_rate": 40.0,
        "min_profit_factor": 1.00,
        "dynamic_profit_factor": True,
        "min_dynamic_profit_factor": 1.00,
        "pf_sample_target_trades": 30,
        "pf_sample_penalty": 0.20,
        "pf_quality_discount": 0.20,
        "pf_score_target": 0.75,
        "pf_confidence_target": 0.80,
        "min_strategy_trades": 12,
        "min_strategy_win_rate": 40.0,
        "require_sample": True,
        "side_check": True,
        "min_side_trades": 12,
        "min_side_win_rate": 40.0,
        "min_strategy_side_trades": 8,
        "min_strategy_side_win_rate": 40.0,
    },
}

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def _deep_merge(base: dict, override: dict) -> dict:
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
    """Thin wrapper around the merged configuration mapping."""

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


INTERVAL_NAMES = {
    "Min1", "Min5", "Min15", "Min30", "Min60",
    "Hour4", "Hour8", "Day1", "Week1", "Month1",
}


def load_config(path: str | Path = "futures_bot/config.yaml") -> Config:
    path = Path(path)
    if load_dotenv is not None:
        # .env beside the config, then project root, existing env wins
        load_dotenv(path.parent / ".env", override=False)
        load_dotenv(Path.cwd() / ".env", override=False)

    user_data: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must contain a YAML mapping")
        user_data = loaded

    merged = _expand_env(_deep_merge(DEFAULTS, user_data))
    _validate(merged)
    return Config(merged, str(path))


def _validate(cfg: dict[str, Any]) -> None:
    mode = str(cfg.get("mode", "live")).lower()
    if mode not in {"live", "backtest"}:
        raise ValueError("mode must be live or backtest")
    cfg["mode"] = mode

    ex = cfg["exchange"]
    if not str(ex.get("base_url", "")).startswith("http"):
        raise ValueError("exchange.base_url must be an http(s) URL")
    if int(ex.get("recv_window", 5000)) > 60_000:
        raise ValueError("exchange.recv_window must be <= 60000")

    market = cfg["market"]
    for key in ("primary_interval", "htf_interval", "fast_interval"):
        if market[key] not in INTERVAL_NAMES:
            raise ValueError(f"market.{key} must be one of {sorted(INTERVAL_NAMES)}")
    if int(market["candle_limit"]) < 60:
        raise ValueError("market.candle_limit must be >= 60")
    if float(market["top_n"]) < 1:
        raise ValueError("market.top_n must be >= 1")

    strategy = cfg["strategy"]
    if not 0 <= float(strategy["entry_score"]) <= 1:
        raise ValueError("strategy.entry_score must be within [0, 1]")
    if float(strategy["min_stop_pct"]) <= 0:
        raise ValueError("strategy.min_stop_pct must be > 0")
    if float(strategy["max_stop_pct"]) < float(strategy["min_stop_pct"]):
        raise ValueError("strategy.max_stop_pct must be >= min_stop_pct")

    risk = cfg["risk"]
    if float(risk["risk_per_trade_pct"]) <= 0:
        raise ValueError("risk.risk_per_trade_pct must be > 0")
    if int(risk["max_positions"]) < 1:
        raise ValueError("risk.max_positions must be >= 1")
    if risk["leverage_mode"] not in {"max", "fixed", "cap"}:
        raise ValueError("risk.leverage_mode must be max, fixed or cap")
    if risk["margin_mode"] not in {"isolated", "cross"}:
        raise ValueError("risk.margin_mode must be isolated or cross")
    if not 0 < float(risk["max_margin_pct"]) <= 100:
        raise ValueError("risk.max_margin_pct must be within (0, 100]")
    if not 0 < float(risk["liquidation_buffer"]) < 1:
        raise ValueError("risk.liquidation_buffer must be within (0, 1)")


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# runtime overrides written by the dashboard
# ---------------------------------------------------------------------------
OVERRIDE_KEYS = {
    "risk.risk_per_trade_pct",
    "risk.max_positions",
    "risk.max_exposure_pct",
    "risk.max_margin_pct",
    "risk.daily_loss_limit_pct",
    "risk.max_drawdown_pct",
    "risk.consecutive_loss_limit",
    "risk.max_trades_per_day",
    "strategy.entry_score",
    "strategy.min_reward_risk",
}


def override_path(cfg: Config) -> Path:
    return Path(cfg.get("engine.state_dir", "futures_state")) / "overrides.json"


def apply_overrides(cfg: Config) -> dict[str, Any]:
    """Apply validated dashboard overrides to a Config. Returns what changed."""
    path = override_path(cfg)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    changed: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if key not in OVERRIDE_KEYS:
            continue
        current = cfg.get(key)
        try:
            if isinstance(current, bool):
                new = bool(value)
            elif isinstance(current, int):
                new = int(value)
            else:
                new = float(value)
        except (TypeError, ValueError):
            continue
        if new != current:
            cfg.set(key, new)
            changed[key] = new
    return changed


def save_overrides(cfg: Config, values: dict[str, Any]) -> dict[str, Any]:
    """Persist whitelisted overrides after validating ranges."""
    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key not in OVERRIDE_KEYS:
            continue
        current = cfg.get(key)
        try:
            if isinstance(current, int) and not isinstance(current, bool):
                parsed = int(value)
            else:
                parsed = float(value)
        except (TypeError, ValueError):
            continue
        if key in {"risk.risk_per_trade_pct"} and not (0.01 <= parsed <= 100):
            continue
        if key in {"risk.max_positions"} and not (1 <= parsed <= 20):
            continue
        if key == "risk.max_trades_per_day" and not (0 <= parsed <= 2_147_483_647):
            continue
        if key in {"risk.max_margin_pct", "risk.max_exposure_pct"} and not (1 <= parsed <= 1000):
            continue
        if key in {"risk.daily_loss_limit_pct", "risk.max_drawdown_pct"} and not (0.1 <= parsed <= 100):
            continue
        if key == "strategy.entry_score" and not (0 <= parsed <= 1):
            continue
        clean[key] = parsed
    if clean:
        path = override_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8")) or {}
            except (OSError, json.JSONDecodeError):
                existing = {}
        existing.update(clean)
        path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    return clean
