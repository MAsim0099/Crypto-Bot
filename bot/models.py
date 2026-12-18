"""Core data structures shared across the bot."""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(slots=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float

    @classmethod
    def from_api(cls, row: list) -> "Candle":
        # MEXC kline row: [openTime, open, high, low, close, volume, closeTime, ...]
        return cls(
            ts=int(row[0]),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
        )


@dataclass
class MarketContext:
    """Everything the strategies need to know about one symbol right now."""

    symbol: str
    candles: list[Candle]
    ind: dict[str, Any]
    price: float
    ts: int
    regime: str = "neutral"
    regime_strength: float = 0.0
    sentiment: float = 0.0
    htf_trend: float = 0.0

    @property
    def closes(self) -> list[float]:
        return [c.close for c in self.candles]

    @property
    def volumes(self) -> list[float]:
        return [c.volume for c in self.candles]

    def last(self, key: str, default: Any = None) -> Any:
        series = self.ind.get(key)
        if not series:
            return default
        return series[-1] if series[-1] is not None else default


@dataclass
class Vote:
    """One strategy's opinion."""

    name: str
    score: float          # -1 (strong short) .. +1 (strong long)
    weight: float
    reason: str = ""


@dataclass
class Decision:
    action: str           # ENTER_LONG | ENTER_SHORT | EXIT | PARTIAL | MOVE_STOP | HOLD
    score: float = 0.0
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Fill:
    symbol: str
    side: str             # BUY | SELL
    qty: float
    price: float
    quote: float
    fee: float
    ts: int
    order_id: str = ""
    simulated: bool = True


@dataclass
class Position:
    """An open trade. Serialisable so the bot can restart without losing state."""

    symbol: str
    qty: float
    entry_price: float
    quote_invested: float
    opened_ts: int
    stop: float
    initial_stop: float
    initial_qty: float
    take_profits: list[float] = field(default_factory=list)
    tp_hit: int = 0
    peak_price: float = 0.0
    trough_price: float = 0.0
    trail_stop: Optional[float] = None
    fees_paid: float = 0.0
    entry_score: float = 0.0
    entry_reason: str = ""
    bars_held: int = 0
    realized_pnl: float = 0.0
    breakeven_done: bool = False

    # ---- derived helpers -------------------------------------------------
    @property
    def side(self) -> str:
        return "LONG"

    @property
    def risk_per_unit(self) -> float:
        return max(self.entry_price - self.initial_stop, 1e-12)

    def notional(self, price: float) -> float:
        return self.qty * price

    def unrealized(self, price: float) -> float:
        return (price - self.entry_price) * self.qty

    def unrealized_pct(self, price: float) -> float:
        if self.entry_price <= 0:
            return 0.0
        return (price - self.entry_price) / self.entry_price

    def r_multiple(self, price: float) -> float:
        return (price - self.entry_price) / self.risk_per_unit

    def open_fees_share(self) -> float:
        return self.fees_paid

    # ---- persistence -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Position":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class TradeRecord:
    symbol: str
    side: str
    qty: float
    entry_price: float
    exit_price: float
    opened_ts: int
    closed_ts: int
    pnl: float
    pnl_pct: float
    fees: float
    reason: str
    entry_score: float = 0.0
    mode: str = "paper"

    @property
    def is_win(self) -> bool:
        return self.pnl > 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NewsItem:
    title: str
    source: str
    published: int          # epoch ms
    url: str = ""
    score: float = 0.0      # -1 .. +1
    matched: list[str] = field(default_factory=list)


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    if b == 0 or math.isnan(b) or math.isinf(b):
        return default
    return a / b
