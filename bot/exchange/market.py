"""Market data access with caching, retries and candle normalisation."""
from __future__ import annotations

import logging
import time
from typing import Any

from ..models import Candle
from .mexc import MexcClient, MexcError

log = logging.getLogger("market")


class MarketData:
    """Wraps the public MEXC endpoints with a short-lived cache.

    The cache matters: the engine may look at 12 symbols every minute, and the
    backtester replays thousands of bars.  We never want to hit the API twice
    for the same thing inside one loop.
    """

    def __init__(self, client: MexcClient, cache_seconds: int = 20):
        self.client = client
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, Any]] = {}

    # ------------------------------------------------------------------ util
    def _cached(self, key: str, ttl: int, producer):
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = producer()
        self._cache[key] = (now, value)
        return value

    def invalidate(self, prefix: str = "") -> None:
        for key in [k for k in self._cache if k.startswith(prefix)]:
            self._cache.pop(key, None)

    # --------------------------------------------------------------- candles
    def candles(self, symbol: str, interval: str = "1m", limit: int = 300) -> list[Candle]:
        def fetch() -> list[Candle]:
            rows = self.client.klines(symbol, interval, limit)
            return [Candle.from_api(r) for r in rows]

        # candles update constantly; cache for one second only
        return self._cached(f"k:{symbol}:{interval}:{limit}", 1, fetch)

    def history(
        self,
        symbol: str,
        interval: str = "15m",
        days: int = 30,
        max_bars: int = 5000,
    ) -> list[Candle]:
        """Page backwards through klines to build a long history for backtests.

        MEXC returns at most 500 bars per call and ignores ``endTime`` unless
        ``startTime`` is also present, so we walk back in explicit windows.
        """
        interval_ms = _interval_to_ms(interval)
        page = 500
        want = min(max_bars, int(days * 86_400_000 / interval_ms) + 200)
        end = int(time.time() * 1000)
        collected: list[Candle] = []
        guard = 0

        while len(collected) < want and guard < 100:
            guard += 1
            start = end - interval_ms * page
            rows = self.client.klines(
                symbol, interval, page, start_time=start, end_time=end
            )
            if not rows:
                break
            batch = sorted((Candle.from_api(r) for r in rows), key=lambda c: c.ts)
            if collected and batch[-1].ts >= collected[0].ts:
                batch = [c for c in batch if c.ts < collected[0].ts]
            if not batch:
                break
            collected = batch + collected
            end = batch[0].ts - 1
            time.sleep(0.05)

        collected.sort(key=lambda c: c.ts)
        # de-duplicate by timestamp
        seen: set[int] = set()
        unique: list[Candle] = []
        for c in collected:
            if c.ts not in seen:
                seen.add(c.ts)
                unique.append(c)
        return unique[-want:]

    # ---------------------------------------------------------------- ticker
    def ticker(self, symbol: str) -> dict[str, Any]:
        return self._cached(f"t:{symbol}", 5, lambda: self.client.ticker_24h(symbol))

    def all_tickers(self) -> list[dict[str, Any]]:
        def fetch():
            data = self.client.ticker_24h()
            return data if isinstance(data, list) else [data]

        return self._cached("t:all", 60, fetch)

    def top_usdt_pairs(self, n: int = 12, min_quote_volume: float = 5_000_000) -> list[str]:
        """Highest-volume USDT spot pairs, used by auto_scan."""
        try:
            tickers = self.all_tickers()
        except MexcError as exc:
            log.warning("ticker fetch failed: %s", exc)
            return []

        ranked: list[tuple[float, str]] = []
        for t in tickers:
            symbol = str(t.get("symbol", ""))
            if not symbol.endswith("USDT"):
                continue
            # skip leveraged tokens and obvious noise
            if any(tag in symbol for tag in ("3L", "3S", "5L", "5S", "UP", "DOWN")):
                continue
            try:
                quote_vol = float(t.get("quoteVolume", 0) or 0)
            except (TypeError, ValueError):
                continue
            if quote_vol >= min_quote_volume:
                ranked.append((quote_vol, symbol))

        ranked.sort(reverse=True)
        return [s for _, s in ranked[:n]]

    # ------------------------------------------------------------ order book
    def spread_bps(self, symbol: str) -> float | None:
        try:
            book = self.client.depth(symbol, 5)
            bids = book.get("bids") or []
            asks = book.get("asks") or []
            if not bids or not asks:
                return None
            best_bid = float(bids[0][0])
            best_ask = float(asks[0][0])
            mid = (best_bid + best_ask) / 2
            if mid <= 0:
                return None
            return (best_ask - best_bid) / mid * 10_000
        except (MexcError, ValueError, IndexError):
            return None

    def orderbook_imbalance(self, symbol: str, depth: int = 20) -> float | None:
        """(bid volume - ask volume) / total, in [-1, 1]. Positive = buy pressure."""
        try:
            book = self.client.depth(symbol, depth)
            bids = book.get("bids") or []
            asks = book.get("asks") or []
            bid_vol = sum(float(p) * float(q) for p, q in bids)
            ask_vol = sum(float(p) * float(q) for p, q in asks)
            total = bid_vol + ask_vol
            if total <= 0:
                return None
            return (bid_vol - ask_vol) / total
        except (MexcError, ValueError, IndexError):
            return None


def _interval_to_ms(interval: str) -> int:
    units = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
    try:
        return int(interval[:-1]) * units[interval[-1]]
    except (KeyError, ValueError):
        return 60_000
