"""Portfolio, accounting and persistent state.

The portfolio is the single source of truth for the bot's own book.  In live
mode the exchange is the source of truth and reconciliation overwrites this
state; the live book is the only forward-trading mode, while the backtester uses
the same accounting on historical simulated fills.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import Fill, Position, Sizing, TradeRecord, now_ms
from .util import atomic_write_json, read_json, utc_day

log = logging.getLogger("futures.portfolio")


class Portfolio:
    def __init__(self, starting_balance: float = 1.0, mode: str = "live"):
        self.mode = mode
        self.starting_balance = float(starting_balance)
        self.balance = float(starting_balance)
        self.positions: dict[str, Position] = {}
        self.trades: list[TradeRecord] = []
        self.peak_equity = float(starting_balance)
        self.consecutive_losses = 0
        self.last_loss_ts = 0
        self.last_exit_ts = 0
        self.daily: dict[str, dict[str, float]] = {}
        self.clock_ms: Optional[int] = None
        self.created_ts = self.now()
        self.updated_ts = self.now()
        self.free_margin_override: Optional[float] = None
        # Net capital moved into (+) or out of (-) the futures wallet since the
        # book was created.  Withdrawals are not trading losses, so risk
        # metrics add this back to equity; deposits must not mask losses.
        self.net_withdrawals = 0.0
        self.note = ""

    def now(self) -> int:
        return int(self.clock_ms) if self.clock_ms else now_ms()

    # ------------------------------------------------------------- valuation
    def with_marks(self, prices: dict[str, float] | None = None) -> dict[str, float]:
        marks = dict(prices or {})
        for symbol, pos in self.positions.items():
            if symbol not in marks or marks[symbol] <= 0:
                marks[symbol] = pos.entry_price
        return marks

    def unrealized(self, prices: dict[str, float] | None = None) -> float:
        marks = self.with_marks(prices)
        return sum(pos.unrealized(marks.get(pos.symbol, pos.entry_price)) for pos in self.positions.values())

    def equity(self, prices: dict[str, float] | None = None) -> float:
        value = self.balance + self.unrealized(prices)
        adjusted = value + self.net_withdrawals
        if adjusted > self.peak_equity:
            self.peak_equity = adjusted
        return value

    def risk_equity(self, prices: dict[str, float] | None = None) -> float:
        """Equity adjusted for external flows, used for drawdown/risk limits."""
        return self.equity(prices) + self.net_withdrawals

    def used_margin(self) -> float:
        return sum(max(0.0, pos.margin) for pos in self.positions.values())

    def reserved_fees(self) -> float:
        return 0.0

    def available(self, prices: dict[str, float] | None = None) -> float:
        if self.free_margin_override is not None:
            return max(0.0, self.free_margin_override)
        return max(0.0, self.balance - self.used_margin())

    def exposure(self, prices: dict[str, float] | None = None) -> float:
        marks = self.with_marks(prices)
        return sum(
            abs(pos.vol) * marks.get(pos.symbol, pos.entry_price) * pos._contract_size
            for pos in self.positions.values()
        )

    def drawdown_pct(self, equity: float | None = None) -> float:
        eq = self.equity() if equity is None else equity
        adjusted = eq + self.net_withdrawals
        if self.peak_equity <= 0:
            return 0.0
        return max(0.0, (self.peak_equity - adjusted) / self.peak_equity * 100.0)

    # --------------------------------------------------------------- daily
    def roll_day(self, equity: float | None = None) -> None:
        day = utc_day(self.clock_ms)
        if day not in self.daily:
            self.daily[day] = {
                "pnl": 0.0,
                "trades": 0.0,
                "start_equity": float(equity if equity is not None else self.equity()),
            }

    def _today(self) -> dict[str, float]:
        self.roll_day()
        return self.daily[utc_day(self.clock_ms)]

    def note_realized(self, pnl: float, count_trade: bool = True) -> None:
        today = self._today()
        today["pnl"] = float(today.get("pnl", 0.0)) + float(pnl)
        if count_trade:
            today["trades"] = float(today.get("trades", 0.0)) + 1

    def realized_today(self) -> float:
        return float(self._today().get("pnl", 0.0))

    def trade_count_today(self) -> int:
        return int(self._today().get("trades", 0.0))

    @property
    def day_start_equity(self) -> float:
        return float(self._today().get("start_equity", self.starting_balance))

    # ------------------------------------------------------------ positions
    def open_position(self, pos: Position, entry_fee: float = 0.0) -> None:
        if pos.symbol in self.positions:
            raise ValueError(f"position already exists for {pos.symbol}")
        pos.fees_paid = float(entry_fee)
        pos.peak_price = max(pos.entry_price, pos.peak_price or pos.entry_price)
        pos.trough_price = min(pos.entry_price, pos.trough_price or pos.entry_price)
        self.positions[pos.symbol] = pos
        # entry commission is paid immediately, margin is reserved separately
        self.balance -= max(0.0, entry_fee)
        self.updated_ts = self.now()

    def reduce_position(
        self,
        symbol: str,
        vol: float,
        fill: Fill,
        reason: str,
        close_remainder: bool = False,
    ) -> Optional[TradeRecord]:
        """Close *vol* contracts. Returns a TradeRecord when the position ends."""
        pos = self.positions.get(symbol)
        if pos is None:
            return None
        vol = min(abs(vol), abs(pos.vol))
        if vol <= 0:
            return None
        size = pos._contract_size
        fraction = vol / abs(pos.vol) if pos.vol else 1.0
        initial_notional = abs(pos.initial_vol) * pos.entry_price * size
        initial_margin = initial_notional / max(1, pos.leverage)
        gross = (fill.price - pos.entry_price) * pos.direction * vol * size
        entry_fee_alloc = pos.fees_paid * fraction
        exit_fee = max(0.0, fill.fee)
        funding_alloc = pos.funding_paid * fraction

        # wallet effect: entry fee was already deducted at open
        self.balance += gross - exit_fee - funding_alloc
        pos.realized_pnl += gross - exit_fee - entry_fee_alloc - funding_alloc
        pos.fees_paid = max(0.0, pos.fees_paid - entry_fee_alloc)
        pos.funding_paid = max(0.0, pos.funding_paid - funding_alloc)
        pos.vol = max(0.0, abs(pos.vol) - vol)
        pos.margin = max(0.0, pos.margin * (1.0 - fraction))

        fully_closed = pos.vol <= max(1e-12, pos.initial_vol * 1e-9)
        if close_remainder:
            pos.vol = 0.0
            fully_closed = True

        self.note_realized(gross - exit_fee - entry_fee_alloc - funding_alloc, count_trade=fully_closed)
        self.last_exit_ts = fill.ts or self.now()
        self.updated_ts = self.now()

        if not fully_closed:
            return None

        self.positions.pop(symbol, None)
        pnl = gross - exit_fee - entry_fee_alloc - funding_alloc
        if pnl < 0:
            self.consecutive_losses += 1
            self.last_loss_ts = fill.ts or self.now()
        else:
            self.consecutive_losses = 0
        record = TradeRecord(
            symbol=pos.symbol,
            side=pos.side,
            strategy=pos.strategy,
            vol=pos.initial_vol,
            notional=abs(pos.initial_vol) * pos.entry_price * size,
            leverage=pos.leverage,
            entry_price=pos.entry_price,
            exit_price=fill.price,
            opened_ts=pos.opened_ts,
            closed_ts=fill.ts or now_ms(),
            pnl=pnl,
            fees=entry_fee_alloc + exit_fee,
            funding=funding_alloc,
            pnl_pct=(pnl / initial_margin * 100.0) if initial_margin > 0 else 0.0,
            reason=reason,
            entry_score=pos.entry_score,
            mode=self.mode,
            external_oid=fill.external_oid or fill.order_id,
        )
        self.trades.append(record)
        return record

    def move_stop(self, symbol: str, stop: float) -> None:
        pos = self.positions.get(symbol)
        if pos is not None:
            pos.stop = float(stop)
            self.updated_ts = self.now()

    def record_funding(self, symbol: str, amount: float) -> None:
        """Positive amount = paid by the position (a cost)."""
        pos = self.positions.get(symbol)
        if pos is not None:
            pos.funding_paid += max(0.0, float(amount))

    def drop(self, symbol: str) -> Optional[Position]:
        return self.positions.pop(symbol, None)

    # ---------------------------------------------------------------- stats
    def stats(self) -> dict[str, Any]:
        trades = self.trades
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl < 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = abs(sum(t.pnl for t in losses))
        fees = sum(t.fees for t in trades)
        funding = sum(t.funding for t in trades)
        avg_win = gross_win / len(wins) if wins else 0.0
        avg_loss = gross_loss / len(losses) if losses else 0.0
        return {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": (len(wins) / len(trades) * 100.0) if trades else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else (gross_win if gross_win > 0 else 0.0),
            "net_pnl": sum(t.pnl for t in trades),
            "fees": fees,
            "funding": funding,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "expectancy": (sum(t.pnl for t in trades) / len(trades)) if trades else 0.0,
            "best": max((t.pnl for t in trades), default=0.0),
            "worst": min((t.pnl for t in trades), default=0.0),
        }

    # ----------------------------------------------------------- persistence
    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "starting_balance": self.starting_balance,
            "balance": self.balance,
            "peak_equity": self.peak_equity,
            "net_withdrawals": self.net_withdrawals,
            "consecutive_losses": self.consecutive_losses,
            "last_loss_ts": self.last_loss_ts,
            "last_exit_ts": self.last_exit_ts,
            "daily": self.daily,
            "created_ts": self.created_ts,
            "updated_ts": self.updated_ts,
            "note": self.note,
            "positions": [p.to_dict() for p in self.positions.values()],
            "trades": [t.to_dict() for t in self.trades[-1000:]],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Portfolio":
        pf = cls(
            starting_balance=float(data.get("starting_balance", 1.0)),
            mode=str(data.get("mode", "live")),
        )
        pf.balance = float(data.get("balance", pf.starting_balance))
        pf.peak_equity = float(data.get("peak_equity", pf.balance))
        pf.net_withdrawals = float(data.get("net_withdrawals", 0.0) or 0.0)
        pf.consecutive_losses = int(data.get("consecutive_losses", 0))
        pf.last_loss_ts = int(data.get("last_loss_ts", 0) or 0)
        pf.last_exit_ts = int(data.get("last_exit_ts", 0) or 0)
        pf.daily = {str(k): dict(v) for k, v in (data.get("daily") or {}).items()}
        pf.created_ts = int(data.get("created_ts", now_ms()))
        pf.updated_ts = int(data.get("updated_ts", now_ms()))
        pf.note = str(data.get("note", ""))
        for raw in data.get("positions") or []:
            try:
                pos = Position.from_dict(raw)
            except Exception as exc:
                log.warning("skipping corrupt position: %s", exc)
                continue
            pf.positions[pos.symbol] = pos
        for raw in data.get("trades") or []:
            try:
                pf.trades.append(TradeRecord(**{
                    k: v for k, v in raw.items()
                    if k in TradeRecord.__dataclass_fields__  # type: ignore[attr-defined]
                }))
            except Exception:
                continue
        return pf

    def save(self, path: str | Path) -> None:
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: str | Path, starting_balance: float = 1.0, mode: str = "live") -> "Portfolio":
        data = read_json(path, None)
        if not data:
            return cls(starting_balance=starting_balance, mode=mode)
        try:
            pf = cls.from_dict(data)
            if not pf.mode:
                pf.mode = mode
            return pf
        except Exception as exc:
            log.error("portfolio load failed (%s), starting fresh", exc)
            return cls(starting_balance=starting_balance, mode=mode)

    def reset(self, starting_balance: float | None = None) -> None:
        self.__init__(  # type: ignore[misc]
            starting_balance=float(starting_balance if starting_balance is not None else self.starting_balance),
            mode=self.mode,
        )

    def summary(self, prices: dict[str, float] | None = None) -> dict[str, Any]:
        eq = self.equity(prices)
        return {
            "mode": self.mode,
            "starting_balance": round(self.starting_balance, 6),
            "balance": round(self.balance, 6),
            "equity": round(eq, 6),
            "available": round(self.available(prices), 6),
            "used_margin": round(self.used_margin(), 6),
            "unrealized": round(self.unrealized(prices), 6),
            "exposure": round(self.exposure(prices), 6),
            "peak_equity": round(self.peak_equity, 6),
            "net_withdrawals": round(self.net_withdrawals, 6),
            "drawdown_pct": round(self.drawdown_pct(eq), 3),
            "realized_today": round(self.realized_today(), 6),
            "trades_today": self.trade_count_today(),
            "open_positions": len(self.positions),
            "consecutive_losses": self.consecutive_losses,
            "stats": self.stats(),
        }


__all__ = ["Portfolio"]
