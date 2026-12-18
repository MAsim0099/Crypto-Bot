"""Telegram notifications with secret scrubbing and rate limiting."""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import requests

log = logging.getLogger("futures.telegram")


class Notifier:
    def __init__(self, config):
        self.cfg = config
        self.enabled = bool(config.get("telegram.enabled", False))
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.notify_entries = bool(config.get("telegram.notify_entries", True))
        self.notify_exits = bool(config.get("telegram.notify_exits", True))
        self.notify_errors = bool(config.get("telegram.notify_errors", True))
        self.notify_risk = bool(config.get("telegram.notify_risk", True))
        self.notify_daily = bool(config.get("telegram.notify_daily", True))
        self._last_send = 0.0
        self._secrets = [
            os.environ.get("MEXC_API_KEY", ""),
            os.environ.get("MEXC_API_SECRET", ""),
        ]
        if not self.token or not self.chat_id:
            if self.enabled:
                log.warning("telegram enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")
            self.enabled = False

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.token and self.chat_id)

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            if secret and len(secret) > 6:
                text = text.replace(secret, "***")
        return text[:3900]

    def send(self, text: str, kind: str = "info") -> bool:
        if not self.ready:
            return False
        if kind == "entry" and not self.notify_entries:
            return False
        if kind == "exit" and not self.notify_exits:
            return False
        if kind == "error" and not self.notify_errors:
            return False
        if kind == "risk" and not self.notify_risk:
            return False
        if kind == "daily" and not self.notify_daily:
            return False
        # gentle rate limit: one message per second
        wait = 1.0 - (time.time() - self._last_send)
        if wait > 0:
            time.sleep(min(1.0, wait))
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={
                    "chat_id": self.chat_id,
                    "text": self._scrub(text),
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=8,
            )
            self._last_send = time.time()
            if resp.status_code >= 400:
                log.warning("telegram rejected message: HTTP %s", resp.status_code)
                return False
            return True
        except requests.RequestException as exc:
            log.warning("telegram send failed: %s", exc)
            return False

    # ------------------------------------------------------------- templates
    def startup(self, mode: str, equity: float, symbols: int) -> None:
        self.send(
            f"<b>Futures bot started</b>\n"
            f"mode: <b>{mode}</b>\n"
            f"equity: <b>{equity:.4f} USDT</b>\n"
            f"contracts scanned: {symbols}",
            kind="info",
        )

    def shutdown(self, reason: str, equity: float, open_positions: int) -> None:
        self.send(
            f"<b>Futures bot stopped</b>\nreason: {self._scrub(reason)}\n"
            f"equity: {equity:.4f} USDT\nopen positions: {open_positions}",
            kind="info",
        )

    def entry(self, pos, fill, score: float, reasons: list[str]) -> None:
        self.send(
            f"<b>OPEN {pos.side} {pos.symbol}</b>\n"
            f"entry: {fill.price:.6g}\nvol: {pos.vol:g} contracts"
            f" ({pos.leverage}x)\n"
            f"margin: {pos.margin:.4f} USDT\n"
            f"stop: {pos.stop:.6g}  target: {pos.take_profit:.6g}\n"
            f"liquidation: {pos.liquidation_price:.6g}\n"
            f"score: {score:.2f}\n"
            f"{chr(10).join('- ' + r for r in reasons[:4])}",
            kind="entry",
        )

    def exit(self, record) -> None:
        self.send(
            f"<b>CLOSE {record.side} {record.symbol}</b>\n"
            f"entry {record.entry_price:.6g} -> exit {record.exit_price:.6g}\n"
            f"PnL: <b>{record.pnl:+.4f} USDT</b> ({record.pnl_pct:+.1f}% on margin)\n"
            f"fees: {record.fees:.4f}  funding: {record.funding:.4f}\n"
            f"reason: {record.reason}",
            kind="exit",
        )

    def error(self, message: str) -> None:
        self.send(f"<b>Error</b>\n{self._scrub(message)}", kind="error")

    def risk(self, message: str) -> None:
        self.send(f"<b>Risk</b>\n{self._scrub(message)}", kind="risk")

    def daily(self, summary: dict[str, Any]) -> None:
        self.send(
            f"<b>Daily summary</b>\n"
            f"equity: {summary.get('equity', 0):.4f} USDT\n"
            f"day PnL: {summary.get('realized_today', 0):+.4f}\n"
            f"trades: {summary.get('trades_today', 0)}\n"
            f"drawdown: {summary.get('drawdown_pct', 0):.2f}%",
            kind="daily",
        )


__all__ = ["Notifier"]
