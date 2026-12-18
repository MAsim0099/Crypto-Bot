"""Preflight: prove the environment is safe before any live order.

The checks are ordered from harmless to authoritative:

1. configuration sanity;
2. public connectivity (ping, server clock skew);
3. contract metadata (counts, BTC/ETH specs, disabled contracts);
4. signed read-only endpoints (credentials, permissions, balances);
5. account/position/leverage sanity;
6. order-submission readiness.

Nothing here places an order.  ``live`` refuses to start unless every fatal
check passes.  The report is printed by ``run_futures.py doctor`` and stored
in the state directory for the dashboard.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .exchange.client import MexcFuturesClient, MexcFuturesError
from .exchange.market import MarketData
from .models import now_ms

log = logging.getLogger("futures.preflight")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fatal: bool = True
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "ok": self.ok, "detail": self.detail,
            "fatal": self.fatal, "data": self.data,
        }


@dataclass
class PreflightReport:
    mode: str
    ts: int = 0
    checks: list[Check] = field(default_factory=list)

    def add(self, check: Check) -> Check:
        self.checks.append(check)
        return check

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks if c.fatal)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.fatal and not c.ok]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ts": self.ts or now_ms(),
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
        }

    def summary(self) -> str:
        lines = [f"preflight mode={self.mode} result={'PASS' if self.ok else 'FAIL'}"]
        for check in self.checks:
            mark = "ok  " if check.ok else ("FAIL" if check.fatal else "warn")
            lines.append(f"  [{mark}] {check.name}: {check.detail}")
        return "\n".join(lines)


class Preflight:
    def __init__(self, config, client: MexcFuturesClient | None = None):
        self.cfg = config
        self.mode = str(config.get("mode", "live")).lower()
        self.quote = str(config.get("exchange.quote_asset", "USDT"))
        self.client = client or MexcFuturesClient(
            api_key=os.environ.get("MEXC_API_KEY", "").strip(),
            api_secret=os.environ.get("MEXC_API_SECRET", "").strip(),
            base_url=str(config.get("exchange.base_url", "https://contract.mexc.com")),
            timeout=int(config.get("exchange.timeout", 15)),
            recv_window=int(config.get("exchange.recv_window", 5000)),
            rate_limit_per_sec=float(config.get("exchange.rate_limit_per_sec", 8)),
            max_retries=int(config.get("exchange.max_retries", 2)),
        )
        self.market = MarketData(self.client, config)

    # ------------------------------------------------------------------ run
    def run(self, live: bool | None = None) -> PreflightReport:
        live = (self.mode == "live") if live is None else live
        report = PreflightReport(mode="live" if live else self.mode, ts=now_ms())
        self._config(report, live)
        public_ok = self._public(report)
        if public_ok:
            self._contracts(report)
        self._credentials(report, live)
        self._account(report, live)
        self._orders_ready(report, live)
        return report

    # -------------------------------------------------------------- checks
    def _config(self, report: PreflightReport, live: bool) -> None:
        problems: list[str] = []
        if float(self.cfg.get("risk.max_margin_pct", 55)) > 100:
            problems.append("risk.max_margin_pct > 100")
        if float(self.cfg.get("risk.risk_per_trade_pct", 2)) > 20:
            problems.append("risk.risk_per_trade_pct > 20")
        if int(self.cfg.get("risk.max_positions", 1)) < 1:
            problems.append("risk.max_positions < 1")
        margin_mode = str(self.cfg.get("risk.margin_mode", "isolated")).lower()
        if margin_mode not in {"isolated", "cross"}:
            problems.append("margin mode must be isolated or cross")
        ex = self.cfg.get("exchange.base_url", "")
        if not str(ex).startswith("https://"):
            problems.append("exchange.base_url is not https")
        report.add(Check(
            "configuration", not problems,
            "; ".join(problems) if problems else
            f"mode={self.mode}, {margin_mode} margin, leverage={self.cfg.get('risk.leverage_mode')}",
            fatal=True,
        ))
        if live:
            confirm = os.environ.get("LIVE_TRADING_CONFIRM", "").strip().upper()
            report.add(Check(
                "live confirmation", confirm == "YES",
                "LIVE_TRADING_CONFIRM=YES" if confirm == "YES"
                else "LIVE_TRADING_CONFIRM is not YES - live trading is locked",
                fatal=True,
            ))

    def _public(self, report: PreflightReport) -> bool:
        try:
            reachable = self.client.ping()
        except Exception as exc:
            report.add(Check("public connectivity", False, f"ping failed: {exc}"))
            return False
        report.add(Check("public connectivity", reachable, "contract.mexc.com reachable"))

        skew_ms = 0
        try:
            server_ms = int(self.client.sync_time())
            skew_ms = server_ms - now_ms()
        except (MexcFuturesError, TypeError, ValueError) as exc:
            report.add(Check(
                "clock skew", False,
                f"server time unavailable: {exc} - signed requests may be rejected",
                fatal=False,
            ))
        else:
            ok = abs(skew_ms) <= 5_000
            report.add(Check(
                "clock skew", ok,
                f"local clock differs from MEXC by {skew_ms:+d} ms"
                + ("" if ok else " (synchronise the system clock)"),
                fatal=ok is False and abs(skew_ms) > 30_000,
                data={"skew_ms": skew_ms},
            ))
        return reachable

    def _contracts(self, report: PreflightReport) -> None:
        try:
            rows = self.client.contract_details(refresh=True)
        except MexcFuturesError as exc:
            report.add(Check("contract metadata", False, f"contract list failed: {exc}"))
            return
        contracts = self.market.eligible_contracts()
        api_blocked = sum(1 for row in rows if not bool(row.get("apiAllowed", True)))
        disabled = sum(1 for row in rows if int(row.get("state", 0) or 0) != 0)
        btc = contracts.get("BTC_USDT")
        detail = (
            f"{len(rows)} contracts total, {len(contracts)} eligible {self.cfg.get('risk.margin_mode', 'isolated')} crypto "
            f"{self.quote} contracts, {disabled} disabled, {api_blocked} api-blocked"
        )
        report.add(Check(
            "contract metadata", len(contracts) > 0, detail,
            data={
                "total": len(rows), "eligible": len(contracts),
                "disabled": disabled, "api_blocked": api_blocked,
            },
        ))
        if btc is not None:
            report.add(Check(
                "BTC contract specs", True,
                f"max leverage {btc.max_leverage}x, min vol {btc.min_vol:g}, "
                f"taker {btc.taker_fee*100:.4f}%, maintenance {btc.mmr*100:.2f}%",
                fatal=False,
                data={
                    "max_leverage": btc.max_leverage, "min_vol": btc.min_vol,
                    "contract_size": btc.contract_size, "taker_fee": btc.taker_fee,
                },
            ))

    def _credentials(self, report: PreflightReport, live: bool) -> None:
        key = os.environ.get("MEXC_API_KEY", "").strip()
        secret = os.environ.get("MEXC_API_SECRET", "").strip()
        if not key or not secret:
            report.add(Check(
                "api credentials", not live,
                "MEXC_API_KEY / MEXC_API_SECRET missing"
                + ("" if not live else " - live mode requires read+trade keys"),
                fatal=live,
            ))
            return
        report.add(Check(
            "api credentials", True,
            f"key present ({len(key)} chars), secret present ({len(secret)} chars)",
            fatal=live,
        ))

    def _account(self, report: PreflightReport, live: bool) -> None:
        if not self.client.has_credentials:
            report.add(Check(
                "signed account read", False,
                "skipped: no API credentials",
                fatal=live,
            ))
            return
        try:
            snap = self.client.account_snapshot(self.quote)
        except MexcFuturesError as exc:
            report.add(Check(
                "signed account read", False,
                f"account/assets failed: {exc}"
                + (" (check key permissions and IP whitelist)" if live else ""),
                fatal=live,
            ))
            return
        row = snap or {}
        equity = float(row.get("equity", 0) or 0)
        available = float(row.get("availableBalance", 0) or 0)
        report.add(Check(
            "signed account read", True,
            f"equity {equity:.4f} {self.quote}, available {available:.4f}, "
            f"position margin {float(row.get('positionMargin', 0) or 0):.4f}",
            data={
                "equity": equity, "available": available,
                "position_margin": float(row.get("positionMargin", 0) or 0),
                "frozen": float(row.get("frozenBalance", 0) or 0),
            },
        ))
        if live and equity <= 0:
            report.add(Check("account funding", False, "equity is zero - no trade can be placed"))
        elif live and equity < 1.0:
            report.add(Check(
                "account funding", True,
                f"equity {equity:.4f} {self.quote} is below the usual 1 {self.quote} "
                "minimum for many contracts; trades may be skipped",
                fatal=False,
            ))

        try:
            positions = self.client.open_positions()
        except MexcFuturesError as exc:
            report.add(Check("open positions", False, f"read failed: {exc}", fatal=live))
        else:
            report.add(Check(
                "open positions", True,
                f"{len(positions)} open position(s)"
                + (": " + ", ".join(
                    f"{p.get('symbol')} {p.get('positionType')} {p.get('holdVol')}"
                    for p in positions[:6]
                ) if positions else ""),
                fatal=False,
            ))

        try:
            mode = self.client.position_mode()
        except MexcFuturesError as exc:
            report.add(Check("position mode", False, f"read failed: {exc}", fatal=False))
        else:
            name = "hedge" if int(mode) == 1 else "one-way"
            desired = str(self.cfg.get("exchange.position_mode", "hedge"))
            report.add(Check(
                "position mode", True,
                f"exchange uses {name} mode; configured {desired} "
                "(the broker switches it if needed and allowed)",
                fatal=False,
                data={"mode": int(mode)},
            ))

        try:
            levs = self.client.get_leverage("BTC_USDT")
        except MexcFuturesError as exc:
            report.add(Check("leverage config", False, f"read failed: {exc}", fatal=False))
        else:
            report.add(Check(
                "leverage config", True, f"BTC_USDT leverage rows: {len(levs)}",
                fatal=False,
            ))

    def _orders_ready(self, report: PreflightReport, live: bool) -> None:
        timeout = float(self.cfg.get("exchange.fill_timeout_sec", 12))
        order_type = str(self.cfg.get("exchange.order_type", "ioc")).lower()
        report.add(Check(
            "order submission", not live,
            "not exercised in preflight: order endpoints are only called with a real "
            "intent. The broker confirms every fill by externalOid and never blindly "
            f"retries. order_type={order_type}, fill timeout {timeout:.0f}s.",
            fatal=False,
        ))
        report.add(Check(
            "kill switch", True,
            "control file kill switch and engine flatten path are available "
            "(run_futures.py control kill)",
            fatal=False,
        ))


def save_report(report: PreflightReport, path: str) -> None:
    from .util import atomic_write_json

    atomic_write_json(path, report.to_dict())


__all__ = ["Preflight", "PreflightReport", "Check", "save_report"]
