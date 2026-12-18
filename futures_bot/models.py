"""Domain models shared by the futures system."""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Sequence


def now_ms() -> int:
    return int(time.time() * 1000)


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    if b == 0 or math.isnan(b) or math.isinf(b):
        return default
    return a / b


# ---------------------------------------------------------------------------
# market data
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float = 0.0

    @classmethod
    def from_mexc(cls, payload: dict[str, list], index: int) -> "Candle":
        """MEXC futures klines arrive as parallel arrays (time, open, ...)."""
        return cls(
            ts=int(payload["time"][index]) * 1000,
            open=float(payload["open"][index]),
            high=float(payload["high"][index]),
            low=float(payload["low"][index]),
            close=float(payload["close"][index]),
            volume=float(payload.get("vol", [0] * (index + 1))[index] or 0),
            amount=float(payload.get("amount", [0] * (index + 1))[index] or 0),
        )


@dataclass
class Contract:
    symbol: str
    base: str
    quote: str
    settle: str
    contract_size: float
    min_vol: float
    max_vol: float
    vol_unit: float
    price_unit: float
    price_scale: int
    vol_scale: int
    min_leverage: int
    max_leverage: int
    taker_fee: float          # fraction, e.g. 0.0001 = 0.01%
    maker_fee: float
    mmr: float                # maintenance margin rate
    imr: float                # initial margin rate at max leverage
    state: int
    api_allowed: bool = True
    is_hidden: bool = False
    is_new: bool = False
    risk_limit_type: str = "BY_VOLUME"
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mexc(cls, d: dict[str, Any]) -> "Contract":
        return cls(
            symbol=str(d["symbol"]),
            base=str(d.get("baseCoin", "")),
            quote=str(d.get("quoteCoin", "USDT")),
            settle=str(d.get("settleCoin", "USDT")),
            contract_size=float(d.get("contractSize", 1) or 1),
            min_vol=float(d.get("minVol", 1) or 1),
            max_vol=float(d.get("maxVol", 0) or 0),
            vol_unit=float(d.get("volUnit", 1) or 1),
            price_unit=float(d.get("priceUnit", 0) or 0),
            price_scale=int(d.get("priceScale", 4) or 4),
            vol_scale=int(d.get("volScale", 0) or 0),
            min_leverage=int(d.get("minLeverage", 1) or 1),
            max_leverage=int(d.get("maxLeverage", 1) or 1),
            taker_fee=float(d.get("takerFeeRate", 0.0002) or 0),
            maker_fee=float(d.get("makerFeeRate", 0) or 0),
            mmr=float(d.get("maintenanceMarginRate", 0.01) or 0.01),
            imr=float(d.get("initialMarginRate", 0.01) or 0.01),
            state=int(d.get("state", 0) or 0),
            api_allowed=bool(d.get("apiAllowed", True)),
            is_hidden=bool(d.get("isHidden", False)),
            is_new=bool(d.get("isNew", False)),
            risk_limit_type=str(d.get("riskLimitType", "BY_VOLUME")),
            raw=d,
        )

    @property
    def enabled(self) -> bool:
        return self.state == 0 and self.api_allowed and not self.is_hidden

    @property
    def concept_plates(self) -> list[str]:
        return [str(x).lower() for x in (self.raw.get("conceptPlate") or [])]

    @property
    def is_tokenised_equity(self) -> bool:
        """Tokenised stocks/ETFs/metals/indices gap outside exchange hours."""
        markers = ("stock", "tradfi", "etf", "stockindex", "usstocks", "metals", "forex")
        return any(marker in plate for plate in self.concept_plates for marker in markers)

    def notional(self, vol: float, price: float) -> float:
        return abs(vol) * self.contract_size * price

    def volume_for_notional(self, notional: float, price: float) -> float:
        if price <= 0 or self.contract_size <= 0:
            return 0.0
        return notional / (self.contract_size * price)

    def fee(self, vol: float, price: float, maker: bool = False) -> float:
        rate = self.maker_fee if maker else self.taker_fee
        return self.notional(vol, price) * rate

    def liquidation_price(self, side: str, entry: float, leverage: int) -> float:
        """Estimated isolated liquidation price (mark price, no fee buffer)."""
        if entry <= 0 or leverage <= 0:
            return 0.0
        imr = 1.0 / leverage
        buffer = max(0.0, imr - self.mmr)
        if side.upper() == "LONG":
            return max(0.0, entry * (1.0 - buffer))
        return entry * (1.0 + buffer)

    def liquidation_distance_pct(self, side: str, entry: float, leverage: int) -> float:
        liq = self.liquidation_price(side, entry, leverage)
        if entry <= 0 or liq <= 0:
            return 0.0
        return abs(entry - liq) / entry * 100.0

    def round_price(self, price: float, mode: str = "nearest") -> float:
        if self.price_unit > 0:
            steps = price / self.price_unit
            if mode == "down":
                steps = math.floor(steps + 1e-9)
            elif mode == "up":
                steps = math.ceil(steps - 1e-9)
            else:
                steps = round(steps)
            # strip binary float noise before values are serialized to the API
            return round(steps * self.price_unit, max(0, self.price_scale))
        return round(price, max(0, self.price_scale))

    def round_volume(self, vol: float, mode: str = "down") -> float:
        if vol <= 0:
            return 0.0
        unit = self.vol_unit if self.vol_unit > 0 else max(10 ** -self.vol_scale, 1e-12)
        steps = vol / unit
        if mode == "down":
            steps = math.floor(steps + 1e-9)
        else:
            steps = round(steps)
        out = steps * unit
        # snap decimal noise to the contract's scale
        return round(out, max(0, self.vol_scale))


@dataclass
class Ticker:
    symbol: str
    last: float
    bid: float
    ask: float
    volume24: float
    amount24: float
    hold_vol: float
    high24: float
    low24: float
    rise_fall_rate: float
    funding_rate: float
    index_price: float
    fair_price: float
    ts: int
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mexc(cls, d: dict[str, Any]) -> "Ticker":
        return cls(
            symbol=str(d.get("symbol", "")),
            last=float(d.get("lastPrice", 0) or 0),
            bid=float(d.get("bid1", 0) or 0),
            ask=float(d.get("ask1", 0) or 0),
            volume24=float(d.get("volume24", 0) or 0),
            amount24=float(d.get("amount24", 0) or 0),
            hold_vol=float(d.get("holdVol", 0) or 0),
            high24=float(d.get("high24Price", 0) or 0),
            low24=float(d.get("lower24Price", 0) or 0),
            rise_fall_rate=float(d.get("riseFallRate", 0) or 0),
            funding_rate=float(d.get("fundingRate", 0) or 0),
            index_price=float(d.get("indexPrice", 0) or 0),
            fair_price=float(d.get("fairPrice", 0) or 0),
            ts=int(d.get("timestamp", 0) or now_ms()),
            raw=d,
        )

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.last

    def spread_bps(self) -> float:
        mid = self.mid
        if mid <= 0 or self.bid <= 0 or self.ask <= 0:
            return 9999.0
        return (self.ask - self.bid) / mid * 10_000.0

    def range_pct(self) -> float:
        if self.last <= 0 or self.low24 <= 0:
            return 0.0
        return (self.high24 - self.low24) / self.last * 100.0

    def open_interest_usdt(self, contract: Contract) -> float:
        return contract.notional(self.hold_vol, self.last)


@dataclass
class OrderBook:
    symbol: str
    bids: list[tuple[float, float]]
    asks: list[tuple[float, float]]
    ts: int

    @property
    def best_bid(self) -> float:
        return self.bids[0][0] if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0][0] if self.asks else 0.0

    def spread_bps(self) -> float:
        bid, ask = self.best_bid, self.best_ask
        if bid <= 0 or ask <= 0:
            return 9999.0
        mid = (bid + ask) / 2
        return (ask - bid) / mid * 10_000 if mid > 0 else 9999.0

    def imbalance(self, levels: int = 15) -> float:
        """(bid notional - ask notional) / total, in [-1, 1]."""
        bid_notional = sum(p * v for p, v in self.bids[:levels])
        ask_notional = sum(p * v for p, v in self.asks[:levels])
        total = bid_notional + ask_notional
        return (bid_notional - ask_notional) / total if total > 0 else 0.0

    def depth_usdt(self, contract: Contract, levels: int = 15) -> float:
        return contract.contract_size * (
            sum(p * v for p, v in self.bids[:levels])
            + sum(p * v for p, v in self.asks[:levels])
        )


@dataclass
class FundingInfo:
    symbol: str
    rate: float
    max_rate: float
    min_rate: float
    collect_cycle: int
    next_settle_time: int
    index_price: float
    fair_price: float
    ts: int
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mexc(cls, symbol: str, d: dict[str, Any]) -> "FundingInfo":
        return cls(
            symbol=symbol,
            rate=float(d.get("fundingRate", 0) or 0),
            max_rate=float(d.get("maxFundingRate", 0) or 0),
            min_rate=float(d.get("minFundingRate", 0) or 0),
            collect_cycle=int(d.get("collectCycle", 8) or 8),
            next_settle_time=int(d.get("nextSettleTime", 0) or 0),
            index_price=float(d.get("idxPrice", 0) or 0),
            fair_price=float(d.get("fairPrice", 0) or 0),
            ts=int(d.get("timestamp", 0) or now_ms()),
            raw=d,
        )


# ---------------------------------------------------------------------------
# intelligence / analysis
# ---------------------------------------------------------------------------
@dataclass
class MacroView:
    risk_on: float = 0.0          # -1 risk-off .. +1 risk-on
    dxy_trend: float = 0.0        # +1 dollar rising (risk-off)
    yields_trend: float = 0.0     # +1 yields rising (risk-off)
    fear_greed: int = 50          # 0 extreme fear .. 100 extreme greed
    btc_dominance: float = 0.0
    ts: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NewsItemView:
    title: str
    source: str
    url: str
    published: int
    score: float
    matched: list[str] = field(default_factory=list)
    category: str = "crypto"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NewsView:
    crypto: float = 0.0
    macro: float = 0.0
    geopolitical: float = 0.0
    confidence: float = 0.0
    count: int = 0
    ts: int = 0
    label: str = "neutral"
    headlines: list[NewsItemView] = field(default_factory=list)
    macro_view: MacroView = field(default_factory=MacroView)
    warnings: list[str] = field(default_factory=list)

    def combined(self) -> float:
        return clamp(0.6 * self.crypto + 0.25 * self.macro + 0.15 * self.geopolitical)

    def to_dict(self) -> dict[str, Any]:
        return {
            "crypto": self.crypto,
            "macro": self.macro,
            "geopolitical": self.geopolitical,
            "confidence": self.confidence,
            "count": self.count,
            "ts": self.ts,
            "label": self.label,
            "headlines": [h.to_dict() for h in self.headlines[:20]],
            "macro_view": self.macro_view.to_dict(),
            "warnings": self.warnings,
        }


@dataclass
class MarketState:
    symbol: str
    contract: Contract
    ticker: Ticker
    candles: dict[str, list[Candle]]
    primary_interval: str
    ind: dict[str, Any]
    regime: str
    regime_strength: float
    structure: dict[str, Any]
    patterns: list[str]
    orderbook: Optional[OrderBook]
    funding: Optional[FundingInfo]
    oi_change_pct: float
    news: NewsView
    ts: int
    data_age_sec: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def price(self) -> float:
        return self.ticker.last or (self.candles[self.primary_interval][-1].close if self.candles.get(self.primary_interval) else 0.0)

    @property
    def primary(self) -> list[Candle]:
        return self.candles.get(self.primary_interval, [])

    @property
    def htf(self) -> list[Candle]:
        out = []
        for key, value in self.candles.items():
            if key != self.primary_interval and value:
                out = value
                break
        return out

    def last(self, key: str, default: Any = None) -> Any:
        series = self.ind.get(key)
        if not series:
            return default
        value = series[-1]
        return value if value is not None else default

    @property
    def atr(self) -> float:
        return float(self.last("atr14", 0.0) or 0.0)

    @property
    def atr_pct(self) -> float:
        return self.atr / self.price * 100.0 if self.price > 0 else 0.0

    @property
    def spread_bps(self) -> float:
        return self.ticker.spread_bps()

    @property
    def volume24(self) -> float:
        return self.ticker.amount24

    @property
    def open_interest_usdt(self) -> float:
        return self.ticker.open_interest_usdt(self.contract)

    def to_summary(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "price": self.price,
            "regime": self.regime,
            "regime_strength": round(self.regime_strength, 3),
            "atr_pct": round(self.atr_pct, 3),
            "spread_bps": round(self.spread_bps, 2),
            "volume24": self.volume24,
            "open_interest_usdt": self.open_interest_usdt,
            "funding_rate": self.funding.rate if self.funding else self.ticker.funding_rate,
            "oi_change_pct": round(self.oi_change_pct, 3),
            "structure": {
                k: v for k, v in self.structure.items()
                if k in {"bias", "bos", "mss", "sweep", "fvg", "order_block", "premium_discount"}
            },
            "patterns": self.patterns[:6],
        }


@dataclass
class AgentReport:
    agent: str
    bias: float
    confidence: float
    evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ts: int = 0
    stale: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StrategySignal:
    strategy: str
    side: str
    score: float
    confidence: float
    stop_pct: float
    reward_risk: float
    reasons: list[str] = field(default_factory=list)
    ts: int = 0

    @property
    def direction(self) -> int:
        return 1 if self.side == "LONG" else -1 if self.side == "SHORT" else 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Sizing:
    ok: bool
    symbol: str = ""
    side: str = ""
    vol: float = 0.0
    notional: float = 0.0
    margin: float = 0.0
    leverage: int = 1
    stop_price: float = 0.0
    take_profit: float = 0.0
    liquidation_price: float = 0.0
    liquidation_distance_pct: float = 0.0
    stop_distance_pct: float = 0.0
    risk_amount: float = 0.0
    fee_round_trip: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Position:
    symbol: str
    side: str                 # LONG / SHORT
    vol: float
    entry_price: float
    leverage: int
    margin: float
    stop: float
    take_profit: float
    opened_ts: int
    initial_stop: float
    initial_vol: float
    peak_price: float
    trough_price: float
    trailing_stop: Optional[float] = None
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    realized_pnl: float = 0.0
    strategy: str = ""
    entry_score: float = 0.0
    entry_reasons: list[str] = field(default_factory=list)
    position_id: int = 0
    liquidation_price: float = 0.0
    breakeven_done: bool = False
    bars_held: int = 0
    tp_hit: int = 0
    external_oid: str = ""
    mode: str = "live"

    @property
    def direction(self) -> int:
        return 1 if self.side == "LONG" else -1

    def notional(self, price: float) -> float:
        return abs(self.vol) * price * self._contract_size

    _contract_size: float = 1.0

    def set_contract_size(self, size: float) -> None:
        self._contract_size = float(size or 1.0)

    def unrealized(self, price: float) -> float:
        return (price - self.entry_price) * self.direction * abs(self.vol) * self._contract_size

    def unrealized_pct(self, price: float) -> float:
        if self.margin <= 0:
            return 0.0
        return self.unrealized(price) / self.margin * 100.0

    def price_move_pct(self, price: float) -> float:
        if self.entry_price <= 0:
            return 0.0
        return (price - self.entry_price) / self.entry_price * 100.0 * self.direction

    def r_multiple(self, price: float) -> float:
        risk = abs(self.entry_price - self.initial_stop)
        if risk <= 0:
            return 0.0
        return (price - self.entry_price) * self.direction / risk

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_contract_size", None)
        data["contract_size"] = self._contract_size
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Position":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in data.items() if k in known and k != "_contract_size"}
        pos = cls(**clean)
        pos._contract_size = float(data.get("contract_size", data.get("_contract_size", 1.0)) or 1.0)
        return pos


@dataclass
class Fill:
    symbol: str
    action: str               # OPEN_LONG / OPEN_SHORT / CLOSE_LONG / CLOSE_SHORT
    vol: float
    price: float
    fee: float
    ts: int
    order_id: str = ""
    external_oid: str = ""
    deal_vol: float = 0.0
    simulated: bool = True
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def side(self) -> str:
        return "LONG" if self.action.endswith("LONG") else "SHORT"

    @property
    def is_open(self) -> bool:
        return self.action.startswith("OPEN")


@dataclass
class TradeRecord:
    symbol: str
    side: str
    strategy: str
    vol: float
    notional: float
    leverage: int
    entry_price: float
    exit_price: float
    opened_ts: int
    closed_ts: int
    pnl: float
    fees: float
    funding: float
    pnl_pct: float
    reason: str
    entry_score: float = 0.0
    mode: str = "live"
    external_oid: str = ""

    @property
    def is_win(self) -> bool:
        return self.pnl > 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Account:
    equity: float
    available: float
    position_margin: float
    frozen: float
    unrealized: float
    currency: str = "USDT"
    ts: int = 0

    @property
    def used_margin(self) -> float:
        return self.position_margin + self.frozen

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ControlState:
    running: bool = True
    paused: bool = False
    kill_switch: bool = False
    flatten_requested: bool = False
    mode: str = "live"
    reason: str = ""
    updated_ts: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ControlState":
        data = data or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Decision:
    action: str               # ENTER_LONG / ENTER_SHORT / EXIT / TRIM / MOVE_STOP / HOLD
    symbol: str
    side: str = ""
    strategy: str = ""
    score: float = 0.0
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stop_price: float = 0.0
    take_profit: float = 0.0
    risk: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScanCandidate:
    symbol: str
    score: float
    price: float
    volume24: float
    open_interest_usdt: float
    spread_bps: float
    range_pct: float
    funding_rate: float
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def series_last(series: Sequence[Any], default: Any = None) -> Any:
    if not series:
        return default
    value = series[-1]
    return value if value is not None else default
