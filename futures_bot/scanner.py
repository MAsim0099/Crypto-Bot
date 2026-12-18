"""Full-market scanner: rank every eligible USDT-M contract.

The scan is deliberately cheap: one bulk ticker call plus the contract cache.
Only the shortlist is sent to the expensive per-symbol analysis.  Delisted
contracts disappear because eligibility requires ``state == 0`` and
``apiAllowed``; new listings are surfaced with an explicit ``new`` flag and a
history warning later in the pipeline.
"""
from __future__ import annotations

import logging
import math
from typing import Any

from .exchange.market import MarketData
from .models import Contract, ScanCandidate, Ticker, clamp
from .util import now_ms

log = logging.getLogger("futures.scanner")


class Scanner:
    def __init__(self, market: MarketData, config):
        self.market = market
        self.cfg = config
        self.min_volume = float(config.get("market.min_volume_24h_usdt", 2_000_000))
        self.min_oi = float(config.get("market.min_open_interest_usdt", 50_000))
        self.max_spread = float(config.get("market.max_spread_bps", 18))
        self.min_atr = float(config.get("market.min_atr_pct", 0.12))
        self.max_atr = float(config.get("market.max_atr_pct", 9.0))
        self.min_price = float(config.get("market.min_price", 0.0))
        self.top_n = int(config.get("market.top_n", 60))
        self.allow_long = bool(config.get("strategy.allow_long", True))
        self.allow_short = bool(config.get("strategy.allow_short", True))

    def rank(self, tickers: dict[str, Ticker] | None = None) -> list[ScanCandidate]:
        contracts = self.market.eligible_contracts()
        tickers = tickers or self.market.tickers()
        candidates: list[ScanCandidate] = []
        for symbol, contract in contracts.items():
            ticker = tickers.get(symbol)
            if ticker is None or ticker.last <= 0:
                continue
            if self.min_price and ticker.last < self.min_price:
                continue
            volume = ticker.amount24
            if volume < self.min_volume:
                continue
            oi = ticker.open_interest_usdt(contract)
            if oi < self.min_oi:
                continue
            spread = ticker.spread_bps()
            if spread > self.max_spread:
                continue
            range_pct = ticker.range_pct()
            candidates.append(
                ScanCandidate(
                    symbol=symbol,
                    score=self._score(ticker, contract, volume, oi, spread, range_pct),
                    price=ticker.last,
                    volume24=volume,
                    open_interest_usdt=oi,
                    spread_bps=spread,
                    range_pct=range_pct,
                    funding_rate=ticker.funding_rate,
                    reasons=self._reasons(ticker, contract, volume, oi, spread),
                )
            )
        candidates.sort(key=lambda c: c.score, reverse=True)
        if self.top_n > 0:
            candidates = candidates[: self.top_n]
        log.debug("scanner ranked %d contracts", len(candidates))
        return candidates

    def _score(
        self, ticker: Ticker, contract: Contract, volume: float,
        oi: float, spread: float, range_pct: float,
    ) -> float:
        volume_score = clamp(math.log10(max(volume, 1.0) / 1_000_000) / 3.0, 0.0, 1.0)
        oi_score = clamp(math.log10(max(oi, 1.0) / 100_000) / 3.0, 0.0, 1.0)
        move_score = clamp(abs(ticker.rise_fall_rate) * 100.0 / 12.0, 0.0, 1.0)
        range_score = clamp((range_pct - 1.0) / 8.0, 0.0, 1.0)
        spread_penalty = clamp((spread / max(self.max_spread, 1e-9)) * 0.20, 0.0, 0.25)
        funding_penalty = clamp(abs(ticker.funding_rate) / 0.003, 0.0, 1.0) * 0.12

        score = (
            0.28 * volume_score
            + 0.18 * oi_score
            + 0.22 * move_score
            + 0.18 * range_score
            + 0.14 * (1.0 - spread_penalty)
        )
        score -= funding_penalty
        if contract.is_new:
            score += 0.06
        if contract.max_leverage < 5:
            score -= 0.05
        return clamp(score, 0.0, 1.0)

    def _reasons(
        self, ticker: Ticker, contract: Contract, volume: float, oi: float,
        spread: float,
    ) -> list[str]:
        reasons = [
            f"24h volume ${volume/1e6:.1f}m",
            f"open interest ${oi/1e6:.1f}m",
            f"spread {spread:.1f}bps",
        ]
        if abs(ticker.rise_fall_rate) >= 0.05:
            reasons.append(f"24h move {ticker.rise_fall_rate*100:+.1f}%")
        if ticker.range_pct() >= 6:
            reasons.append(f"24h range {ticker.range_pct():.1f}%")
        if contract.is_new:
            reasons.append("newly listed")
        if abs(ticker.funding_rate) >= 0.001:
            reasons.append(f"funding {ticker.funding_rate*100:+.3f}%")
        return reasons

    def deep(
        self, candidates: list[ScanCandidate], only: int | None = None,
    ) -> list[ScanCandidate]:
        limit = only if only is not None else int(self.cfg.get("market.deep_n", 24))
        return candidates[: max(1, limit)]


__all__ = ["Scanner"]
