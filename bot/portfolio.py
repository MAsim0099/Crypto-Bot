"""Portfolio accounting: cash, positions, equity, statistics.

This module is the single source of truth for money.  Brokers only execute
orders and return fills; the portfolio decides what those fills mean.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterable

from .models import Fill, Position, TradeRecord, now_ms
from .util import utc_day

log = logging.getLogger("portfolio")

_EPS = 1e-12


class Portfolio:
    def __init__(
        self,
        starting_balance: float,
        fee_pct: float = 0.1,
        mode: str = "paper",
    ):
        self.starting_balance = float(starting_balance)
        self.cash = float(starting_balance)
        self.fee_pct = float(fee_pct)
        self.mode = mode
        self.positions: dict[str, Position] = {}
        self.closed: list[TradeRecord] = []
        self.realized_pnl = 0.0
        self.total_fees = 0.0
        self.equity_curve: list[tuple[int, float]] = []
        self.peak_equity = float(starting_balance)

        # daily bookkeeping
        self.day = utc_day()
        self.day_start_equity = float(starting_balance)
        self.day_realized = 0.0
        self.trades_today = 0
        self.last_exit_ts = 0
        self.last_loss_ts = 0
        self.halted_today = False
        self.halt_reason = ""

    # ------------------------------------------------------------------ money
    def equity(self, prices: dict[str, float]) -> float:
        total = self.cash
        for symbol, pos in self.positions.items():
            price = prices.get(symbol, pos.entry_price)
            total += pos.qty * price
        return total

    def exposure(self, prices: dict[str, float]) -> float:
        total = 0.0
        for symbol, pos in self.positions.items():
            total += pos.qty * prices.get(symbol, pos.entry_price)
        return total

    def unrealized(self, prices: dict[str, float]) -> float:
        total = 0.0
        for symbol, pos in self.positions.items():
            total += pos.unrealized(prices.get(symbol, pos.entry_price))
        return total

    def total_value(self, prices: dict[str, float]) -> float:
        return self.equity(prices)

    # ------------------------------------------------------------- positions
    def add_position(self, position: Position, fill: Fill) -> None:
        self.cash -= fill.quote + fill.fee
        self.total_fees += fill.fee
        self.positions[position.symbol] = position
        self.trades_today += 1
        log.info(
            "OPEN  %s qty=%.8f @ %.6f cost=%s fee=%s stop=%.6f",
            position.symbol,
            position.qty,
            position.entry_price,
            fill.quote,
            fill.fee,
            position.stop,
        )

    def reduce_position(
        self,
        symbol: str,
        qty: float,
        fill: Fill,
        reason: str,
        close_remainder: bool = False,
    ) -> TradeRecord | None:
        """Sell *qty* of *symbol*. Returns a TradeRecord when fully closed.

        ``close_remainder`` writes off whatever is left after the sell.  Live
        mode uses it when the exchange step size leaves an unsellable dust
        remainder smaller than the minimum order.
        """
        pos = self.positions.get(symbol)
        if pos is None:
            log.warning("reduce_position: no open position for %s", symbol)
            return None

        qty = min(qty, pos.qty)
        if qty <= _EPS:
            return None

        fraction = qty / pos.qty if pos.qty else 1.0
        entry_fee_share = pos.fees_paid * fraction
        gross = (fill.price - pos.entry_price) * qty
        net = gross - entry_fee_share - fill.fee

        self.cash += fill.quote - fill.fee
        self.total_fees += fill.fee
        self.realized_pnl += net
        self.day_realized += net
        pos.realized_pnl += net
        pos.qty -= qty
        pos.fees_paid -= entry_fee_share
        self.last_exit_ts = fill.ts
        if net < 0:
            self.last_loss_ts = fill.ts

        closed = pos.qty <= max(_EPS, pos.initial_qty * 1e-6)
        if close_remainder and not closed:
            pos.qty = 0.0
            closed = True
        record: TradeRecord | None = None
        if closed:
            record = TradeRecord(
                symbol=symbol,
                side=pos.side,
                qty=pos.initial_qty,
                entry_price=pos.entry_price,
                exit_price=fill.price,
                opened_ts=pos.opened_ts,
                closed_ts=fill.ts,
                pnl=pos.realized_pnl,
                pnl_pct=(
                    pos.realized_pnl / pos.quote_invested * 100.0
                    if pos.quote_invested
                    else 0.0
                ),
                fees=pos.fees_paid + fill.fee,
                reason=reason,
                entry_score=pos.entry_score,
                mode=self.mode,
            )
            self.closed.append(record)
            del self.positions[symbol]
            log.info(
                "CLOSE %s %s pnl=%+.6f (%+.2f%%) reason=%s",
                symbol,
                "WIN " if record.pnl > 0 else "LOSS",
                record.pnl,
                record.pnl_pct,
                reason,
            )
        else:
            log.info(
                "TRIM  %s qty=%.8f @ %.6f net=%+.6f reason=%s",
                symbol,
                qty,
                fill.price,
                net,
                reason,
            )
        return record

    def move_stop(self, symbol: str, new_stop: float) -> None:
        pos = self.positions.get(symbol)
        if pos is None:
            return
        if new_stop > pos.stop:
            pos.stop = new_stop

    # ------------------------------------------------------------- day cycle
    def roll_day(self, prices: dict[str, float], force: bool = False) -> bool:
        today = utc_day()
        if not force and today == self.day:
            return False
        self.day = today
        self.day_start_equity = self.equity(prices)
        self.day_realized = 0.0
        self.trades_today = 0
        self.halted_today = False
        self.halt_reason = ""
        log.info("new UTC day %s - day start equity %s", today, self.day_start_equity)
        return True

    def halt(self, reason: str) -> None:
        if not self.halted_today:
            self.halted_today = True
            self.halt_reason = reason
            log.warning("TRADING HALTED for today: %s", reason)

    def record_equity(self, prices: dict[str, float], ts: int | None = None) -> float:
        eq = self.equity(prices)
        self.peak_equity = max(self.peak_equity, eq)
        self.equity_curve.append((ts or now_ms(), eq))
        if len(self.equity_curve) > 200_000:
            self.equity_curve = self.equity_curve[-100_000:]
        return eq

    def day_pnl(self, prices: dict[str, float]) -> float:
        return self.equity(prices) - self.day_start_equity

    def day_pnl_pct(self, prices: dict[str, float]) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return self.day_pnl(prices) / self.day_start_equity * 100.0

    # --------------------------------------------------------------- metrics
    def stats(self, prices: dict[str, float] | None = None) -> dict[str, Any]:
        prices = prices or {}
        closed = self.closed
        wins = [t for t in closed if t.pnl > 0]
        losses = [t for t in closed if t.pnl <= 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = abs(sum(t.pnl for t in losses))
        equity = (
            self.equity(prices)
            if prices
            else (self.equity_curve[-1][1] if self.equity_curve else self.cash)
        )

        max_dd = 0.0
        peak = self.starting_balance
        for _, value in self.equity_curve:
            peak = max(peak, value)
            if peak > 0:
                max_dd = max(max_dd, (peak - value) / peak * 100.0)

        return {
            "trades": len(closed),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": (len(wins) / len(closed) * 100.0) if closed else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else float("inf") if gross_win > 0 else 0.0,
            "avg_win": (gross_win / len(wins)) if wins else 0.0,
            "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
            "expectancy": (sum(t.pnl for t in closed) / len(closed)) if closed else 0.0,
            "realized_pnl": self.realized_pnl,
            "total_fees": self.total_fees,
            "equity": equity,
            "return_pct": (
                (equity - self.starting_balance) / self.starting_balance * 100.0
                if self.starting_balance
                else 0.0
            ),
            "max_drawdown_pct": max_dd,
            "open_positions": len(self.positions),
        }

    # ----------------------------------------------------------- persistence
    def to_dict(self) -> dict[str, Any]:
        return {
            "starting_balance": self.starting_balance,
            "cash": self.cash,
            "fee_pct": self.fee_pct,
            "mode": self.mode,
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "closed": [asdict(t) for t in self.closed[-2000:]],
            "realized_pnl": self.realized_pnl,
            "total_fees": self.total_fees,
            "equity_curve": self.equity_curve[-5000:],
            "peak_equity": self.peak_equity,
            "day": self.day,
            "day_start_equity": self.day_start_equity,
            "day_realized": self.day_realized,
            "trades_today": self.trades_today,
            "last_exit_ts": self.last_exit_ts,
            "last_loss_ts": self.last_loss_ts,
            "halted_today": self.halted_today,
            "halt_reason": self.halt_reason,
        }

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2)
        tmp.replace(path)

    @classmethod
    def load(
        cls, path: str | Path, starting_balance: float, fee_pct: float, mode: str
    ) -> "Portfolio":
        path = Path(path)
        if not path.exists():
            return cls(starting_balance, fee_pct, mode)
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            log.error("could not load state (%s), starting fresh", exc)
            return cls(starting_balance, fee_pct, mode)

        pf = cls(
            float(data.get("starting_balance", starting_balance)),
            float(data.get("fee_pct", fee_pct)),
            str(data.get("mode", mode)),
        )
        pf.cash = float(data.get("cash", starting_balance))
        pf.realized_pnl = float(data.get("realized_pnl", 0.0))
        pf.total_fees = float(data.get("total_fees", 0.0))
        pf.peak_equity = float(data.get("peak_equity", pf.cash))
        pf.day = str(data.get("day", pf.day))
        pf.day_start_equity = float(data.get("day_start_equity", pf.cash))
        pf.day_realized = float(data.get("day_realized", 0.0))
        pf.trades_today = int(data.get("trades_today", 0))
        pf.last_exit_ts = int(data.get("last_exit_ts", 0))
        pf.last_loss_ts = int(data.get("last_loss_ts", 0))
        pf.halted_today = bool(data.get("halted_today", False))
        pf.halt_reason = str(data.get("halt_reason", ""))
        pf.equity_curve = [tuple(x) for x in data.get("equity_curve", [])]
        for symbol, raw in (data.get("positions") or {}).items():
            try:
                pf.positions[symbol] = Position.from_dict(raw)
            except TypeError as exc:
                log.warning("skipping corrupt position %s: %s", symbol, exc)
        for raw in data.get("closed") or []:
            try:
                pf.closed.append(TradeRecord(**raw))
            except TypeError:
                continue
        return pf

    def summary_line(self, prices: dict[str, float]) -> str:
        s = self.stats(prices)
        return (
            f"equity={s['equity']:.6f} cash={self.cash:.6f} "
            f"open={s['open_positions']} trades={s['trades']} "
            f"win={s['win_rate']:.0f}% pnl={s['realized_pnl']:+.6f} "
            f"fees={s['total_fees']:.6f}"
        )
