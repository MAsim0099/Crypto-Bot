"""SQLite persistence.

SQLite is the default and is enough for a single-process bot; the schema and
the small data-access layer keep an upgrade to PostgreSQL straightforward.
Every write is parameterised and every JSON column is encoded explicitly.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import Decision, Fill, Position, TradeRecord, now_ms
from .util import utc_day

log = logging.getLogger("futures.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    opened_ts INTEGER,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    strategy TEXT,
    vol REAL,
    notional REAL,
    leverage INTEGER,
    entry_price REAL,
    exit_price REAL,
    pnl REAL,
    fees REAL,
    funding REAL,
    pnl_pct REAL,
    reason TEXT,
    mode TEXT,
    external_oid TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    symbol TEXT,
    action TEXT,
    side TEXT,
    score REAL,
    confidence REAL,
    strategy TEXT,
    reasons TEXT,
    warnings TEXT,
    meta TEXT,
    mode TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(ts);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    symbol TEXT,
    external_oid TEXT,
    order_id TEXT,
    action TEXT,
    vol REAL,
    price REAL,
    fee REAL,
    simulated INTEGER,
    raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_ts ON orders(ts);

CREATE TABLE IF NOT EXISTS equity (
    ts INTEGER PRIMARY KEY,
    equity REAL,
    balance REAL,
    available REAL,
    used_margin REAL,
    unrealized REAL,
    exposure REAL,
    drawdown_pct REAL,
    open_positions INTEGER
);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity(ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    level TEXT,
    kind TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    symbol TEXT,
    score REAL,
    price REAL,
    volume24 REAL,
    open_interest REAL,
    spread_bps REAL,
    range_pct REAL,
    funding_rate REAL,
    reasons TEXT
);
CREATE INDEX IF NOT EXISTS idx_scans_ts ON scans(ts);

CREATE TABLE IF NOT EXISTS daily (
    day TEXT PRIMARY KEY,
    start_equity REAL,
    end_equity REAL,
    pnl REAL,
    trades INTEGER,
    fees REAL,
    updated_ts INTEGER
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            columns = {
                row[1] for row in self.conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            if "opened_ts" not in columns:
                self.conn.execute("ALTER TABLE trades ADD COLUMN opened_ts INTEGER")
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cur

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    # ---------------------------------------------------------------- writes
    def trade(self, record: TradeRecord) -> None:
        self._execute(
            """INSERT INTO trades
               (ts, opened_ts, symbol, side, strategy, vol, notional, leverage, entry_price,
                exit_price, pnl, fees, funding, pnl_pct, reason, mode, external_oid)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                record.closed_ts or now_ms(), record.opened_ts or record.closed_ts,
                record.symbol, record.side,
                record.strategy, record.vol, record.notional, record.leverage,
                record.entry_price, record.exit_price, record.pnl, record.fees,
                record.funding, record.pnl_pct, record.reason, record.mode,
                record.external_oid,
            ),
        )

    def order(self, fill: Fill) -> None:
        self._execute(
            """INSERT INTO orders
               (ts, symbol, external_oid, order_id, action, vol, price, fee, simulated, raw)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                fill.ts or now_ms(), fill.symbol, fill.external_oid, fill.order_id,
                fill.action, fill.vol, fill.price, fill.fee, 1 if fill.simulated else 0,
                json.dumps(fill.raw, default=str)[:20000],
            ),
        )

    def decision(self, decision: Decision, mode: str = "live") -> None:
        self._execute(
            """INSERT INTO decisions
               (ts, symbol, action, side, score, confidence, strategy, reasons, warnings, meta, mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                decision.ts or now_ms(), decision.symbol, decision.action,
                decision.side, decision.score, decision.confidence,
                decision.strategy, json.dumps(decision.reasons[:20]),
                json.dumps(decision.warnings[:20]),
                json.dumps(decision.meta, default=str)[:20000], mode,
            ),
        )

    def event(self, level: str, kind: str, message: str, ts: int | None = None) -> None:
        self._execute(
            "INSERT INTO events (ts, level, kind, message) VALUES (?,?,?,?)",
            (ts or now_ms(), level.upper(), kind, message[:2000]),
        )

    def scan(self, rows: list[dict[str, Any]]) -> None:
        ts = now_ms()
        self._execute("DELETE FROM scans WHERE ts < ?", (ts - 86_400_000 * 3,))
        with self._lock:
            self.conn.executemany(
                """INSERT INTO scans
                   (ts, symbol, score, price, volume24, open_interest, spread_bps,
                    range_pct, funding_rate, reasons)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        ts, r.get("symbol"), r.get("score", 0.0), r.get("price", 0.0),
                        r.get("volume24", 0.0), r.get("open_interest_usdt", 0.0),
                        r.get("spread_bps", 0.0), r.get("range_pct", 0.0),
                        r.get("funding_rate", 0.0),
                        json.dumps(r.get("reasons", [])[:8]),
                    )
                    for r in rows
                ],
            )
            self.conn.commit()

    def equity(self, portfolio, prices: dict[str, float] | None = None) -> None:
        eq = portfolio.equity(prices)
        self._execute(
            """INSERT OR REPLACE INTO equity
               (ts, equity, balance, available, used_margin, unrealized, exposure,
                drawdown_pct, open_positions)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                now_ms(), eq, portfolio.balance, portfolio.available(prices),
                portfolio.used_margin(), portfolio.unrealized(prices),
                portfolio.exposure(prices), portfolio.drawdown_pct(eq),
                len(portfolio.positions),
            ),
        )

    def daily(self, portfolio) -> None:
        day = utc_day()
        stats = portfolio.stats()
        today = portfolio.daily.get(day, {})
        self._execute(
            """INSERT INTO daily (day, start_equity, end_equity, pnl, trades, fees, updated_ts)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(day) DO UPDATE SET
                 end_equity=excluded.end_equity, pnl=excluded.pnl,
                 trades=excluded.trades, fees=excluded.fees, updated_ts=excluded.updated_ts""",
            (
                day, float(today.get("start_equity", portfolio.starting_balance)),
                portfolio.equity(), float(today.get("pnl", 0.0)),
                int(today.get("trades", 0)), stats.get("fees", 0.0), now_ms(),
            ),
        )

    def set_meta(self, key: str, value: Any) -> None:
        self._execute(
            "INSERT INTO meta (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, default=str)),
        )

    def get_meta(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value"])
        except (TypeError, json.JSONDecodeError):
            return default

    # ---------------------------------------------------------------- reads
    def recent_trades(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._query("SELECT * FROM trades ORDER BY ts DESC LIMIT ?", (limit,))

    def order_oids(self, symbol: str, since_ts: int = 0) -> set[str]:
        rows = self._query(
            "SELECT external_oid FROM orders WHERE symbol = ? AND ts >= ?",
            (symbol, int(since_ts or 0)),
        )
        return {str(r["external_oid"]) for r in rows if r.get("external_oid")}

    def recent_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM decisions ORDER BY ts DESC LIMIT ?", (limit,))
        for row in rows:
            for key in ("reasons", "warnings", "meta"):
                try:
                    row[key] = json.loads(row.get(key) or "null")
                except (TypeError, json.JSONDecodeError):
                    row[key] = None
        return rows

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._query("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,))

    def latest_scans(self, limit: int = 40) -> list[dict[str, Any]]:
        rows = self._query(
            """SELECT * FROM scans WHERE ts = (SELECT MAX(ts) FROM scans)
               ORDER BY score DESC LIMIT ?""",
            (limit,),
        )
        for row in rows:
            try:
                row["reasons"] = json.loads(row.get("reasons") or "[]")
            except (TypeError, json.JSONDecodeError):
                row["reasons"] = []
        return rows

    def equity_curve(self, hours: int = 24, limit: int = 2000) -> list[dict[str, Any]]:
        cutoff = now_ms() - hours * 3_600_000
        return self._query(
            "SELECT * FROM equity WHERE ts >= ? ORDER BY ts ASC LIMIT ?",
            (cutoff, limit),
        )

    def daily_history(self, days: int = 30) -> list[dict[str, Any]]:
        return self._query("SELECT * FROM daily ORDER BY day DESC LIMIT ?", (days,))

    def trade_stats(self) -> dict[str, Any]:
        rows = self._query(
            """SELECT
                 COUNT(*) AS trades,
                 COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END),0) AS wins,
                 COALESCE(SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END),0) AS losses,
                 COALESCE(SUM(pnl),0) AS net_pnl,
                 COALESCE(SUM(fees),0) AS fees,
                 COALESCE(SUM(funding),0) AS funding,
                 COALESCE(SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END),0) AS gross_win,
                 COALESCE(SUM(CASE WHEN pnl < 0 THEN -pnl ELSE 0 END),0) AS gross_loss
               FROM trades"""
        )
        row = rows[0] if rows else {}
        trades = int(row.get("trades", 0) or 0)
        wins = int(row.get("wins", 0) or 0)
        gross_loss = float(row.get("gross_loss", 0) or 0)
        gross_win = float(row.get("gross_win", 0) or 0)
        row["win_rate"] = (wins / trades * 100.0) if trades else 0.0
        row["profit_factor"] = (gross_win / gross_loss) if gross_loss > 0 else gross_win
        return row

    def strategy_stats(self) -> list[dict[str, Any]]:
        return self._query(
            """SELECT strategy,
                      COUNT(*) AS trades,
                      COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END),0) AS wins,
                      COALESCE(SUM(pnl),0) AS net_pnl,
                      COALESCE(SUM(fees),0) AS fees
               FROM trades GROUP BY strategy ORDER BY net_pnl DESC"""
        )

    def prune(self, days: int = 30) -> None:
        cutoff = now_ms() - days * 86_400_000
        for table in ("decisions", "orders", "events", "scans"):
            self._execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
        self._execute("DELETE FROM equity WHERE ts < ?", (cutoff,))

    def ping(self) -> bool:
        try:
            self._query("SELECT 1")
            return True
        except sqlite3.Error:
            return False


__all__ = ["Database"]
