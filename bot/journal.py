"""SQLite trade journal. Optional but invaluable: it is your audit trail."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from .models import TradeRecord

log = logging.getLogger("journal")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    qty         REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price  REAL NOT NULL,
    opened_ts   INTEGER NOT NULL,
    closed_ts   INTEGER NOT NULL,
    pnl         REAL NOT NULL,
    pnl_pct     REAL NOT NULL,
    fees        REAL NOT NULL,
    reason      TEXT,
    entry_score REAL,
    mode        TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_closed ON trades(closed_ts);
CREATE TABLE IF NOT EXISTS equity (
    ts     INTEGER NOT NULL,
    equity REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity(ts);
CREATE TABLE IF NOT EXISTS events (
    ts      INTEGER NOT NULL,
    level   TEXT,
    kind    TEXT,
    message TEXT
);
"""


class Journal:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------ write
    def log_trade(self, trade: TradeRecord) -> None:
        try:
            self.conn.execute(
                """INSERT INTO trades
                   (symbol, side, qty, entry_price, exit_price, opened_ts, closed_ts,
                    pnl, pnl_pct, fees, reason, entry_score, mode)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trade.symbol,
                    trade.side,
                    trade.qty,
                    trade.entry_price,
                    trade.exit_price,
                    trade.opened_ts,
                    trade.closed_ts,
                    trade.pnl,
                    trade.pnl_pct,
                    trade.fees,
                    trade.reason,
                    trade.entry_score,
                    trade.mode,
                ),
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            log.warning("journal write failed: %s", exc)

    def log_equity(self, ts: int, equity: float) -> None:
        try:
            self.conn.execute("INSERT INTO equity (ts, equity) VALUES (?,?)", (ts, equity))
            self.conn.commit()
        except sqlite3.Error:
            pass

    def log_event(self, ts: int, level: str, kind: str, message: str) -> None:
        try:
            self.conn.execute(
                "INSERT INTO events (ts, level, kind, message) VALUES (?,?,?,?)",
                (ts, level, kind, message[:2000]),
            )
            self.conn.commit()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------- read
    def recent_trades(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            cur = self.conn.execute(
                "SELECT * FROM trades ORDER BY closed_ts DESC LIMIT ?", (limit,)
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        except sqlite3.Error:
            return []

    def summary(self) -> dict[str, Any]:
        try:
            cur = self.conn.execute(
                """SELECT COUNT(*), SUM(pnl), SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN pnl<=0 THEN 1 ELSE 0 END)
                   FROM trades"""
            )
            count, total, wins, losses = cur.fetchone()
            return {
                "count": count or 0,
                "total_pnl": total or 0.0,
                "wins": wins or 0,
                "losses": losses or 0,
            }
        except sqlite3.Error:
            return {"count": 0, "total_pnl": 0.0, "wins": 0, "losses": 0}
