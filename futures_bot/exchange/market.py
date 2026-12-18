"""Public futures market data with caching, discovery and history paging.

The scanner needs two very different access patterns:

* **breadth** - one bulk ticker call covers every contract, so ranking the
  whole exchange is cheap;
* **depth** - candles, order book and funding are per symbol, so only the
  shortlist is analysed deeply.

Both live under :class:`MarketData`.  Nothing here is cached forever: contract
metadata is refreshed every few minutes so new listings appear and delisted
contracts disappear.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from ..models import Candle, Contract, FundingInfo, OrderBook, Ticker, now_ms
from ..util import interval_seconds
from .client import MexcFuturesClient, MexcFuturesError

log = logging.getLogger("futures.market")

# Non-crypto instruments listed as USDT-M "futures" on MEXC (tokenised
# equities, metals, indices, FX).  They gap outside exchange hours and have
# completely different microstructure, so they are excluded by default.
DEFAULT_NON_CRYPTO = [
    "STOCK", "XAU", "XAG", "XPT", "XPD", "OIL", "WTI", "BRENT",
    "SPX", "NDX", "DJI", "KORU", "TSLX", "EUR", "GBP", "JPY", "CNH",
]


class MarketData:
    def __init__(self, client: MexcFuturesClient, config):
        self.client = client
        self.cfg = config
        self._klines: dict[tuple[str, str], tuple[float, list[Candle]]] = {}
        self._tickers: tuple[float, dict[str, Ticker]] = (0.0, {})
        self._funding: dict[str, tuple[float, FundingInfo]] = {}
        self._contracts: dict[str, Contract] = {}
        self._contracts_ts = 0.0
        self._hold_vol: dict[str, tuple[float, float]] = {}
        self._exclude_keywords = [
            str(x).upper()
            for x in (config.get("market.exclude_base_keywords") or DEFAULT_NON_CRYPTO)
        ]
        self._exclude_symbols = {
            str(x).upper() for x in (config.get("market.exclude_symbols") or [])
        }
        self.quote = str(config.get("exchange.quote_asset", "USDT"))
        self.cache_seconds = float(config.get("market.kline_cache_seconds", 2))
        self.min_volume = float(config.get("market.min_volume_24h_usdt", 2_000_000))
        self.min_oi = float(config.get("market.min_open_interest_usdt", 50_000))
        self.max_spread = float(config.get("market.max_spread_bps", 18))
        self.min_price = float(config.get("market.min_price", 0.0))
        self.max_contracts = int(config.get("market.max_contracts", 0) or 0)

    # ------------------------------------------------------------- contracts
    def contracts(self, refresh: bool = False) -> dict[str, Contract]:
        if refresh or not self._contracts or time.time() - self._contracts_ts > 300:
            rows = self.client.contract_details(refresh=True)
            out: dict[str, Contract] = {}
            for row in rows:
                try:
                    contract = Contract.from_mexc(row)
                except (KeyError, TypeError, ValueError):
                    continue
                if contract.quote != self.quote or contract.settle != self.quote:
                    continue
                out[contract.symbol] = contract
            self._contracts = out
            self._contracts_ts = time.time()
            log.info("contract metadata refreshed: %d %s contracts", len(out), self.quote)
        return self._contracts

    def contract(self, symbol: str) -> Contract | None:
        symbol = symbol.upper()
        got = self.contracts().get(symbol)
        if got is None:
            got = self.contracts(refresh=True).get(symbol)
        return got

    def is_crypto(self, contract: Contract) -> bool:
        base = contract.base.upper()
        if contract.symbol in self._exclude_symbols:
            return False
        if contract.is_tokenised_equity:
            return False
        for word in self._exclude_keywords:
            if word and word in base:
                return False
        return True

    def eligible_contracts(self) -> dict[str, Contract]:
        out: dict[str, Contract] = {}
        desired_open_type = 2 if str(self.cfg.get("risk.margin_mode", "isolated")).lower() == "cross" else 1
        for symbol, contract in self.contracts().items():
            if not contract.enabled or not self.is_crypto(contract):
                continue
            try:
                supported_open_type = int(contract.raw.get("positionOpenType", 3) or 3)
            except (TypeError, ValueError):
                supported_open_type = 0
            if supported_open_type not in {desired_open_type, 3}:
                continue
            if contract.max_leverage < 1 or contract.min_vol <= 0:
                continue
            if self.min_price and 0 < contract.raw.get("lastPrice", 0) < self.min_price:
                continue
            out[symbol] = contract
        if self.max_contracts > 0:
            out = dict(sorted(out.items())[: self.max_contracts])
        return out

    # --------------------------------------------------------------- tickers
    def tickers(self, refresh: bool = False, ttl: float = 1.0) -> dict[str, Ticker]:
        ts, cached = self._tickers
        if cached and not refresh and time.time() - ts < ttl:
            return cached
        rows = self.client.tickers()
        out: dict[str, Ticker] = {}
        for row in rows:
            try:
                ticker = Ticker.from_mexc(row)
            except (TypeError, ValueError):
                continue
            if ticker.symbol:
                out[ticker.symbol] = ticker
        self._tickers = (time.time(), out)
        return out

    def ticker(self, symbol: str) -> Ticker | None:
        symbol = symbol.upper()
        got = self.tickers().get(symbol)
        if got is None:
            rows = self.client.tickers(symbol)
            if rows:
                got = Ticker.from_mexc(rows[0])
        return got

    def spread_bps(self, ticker: Ticker) -> float:
        return ticker.spread_bps()

    # ---------------------------------------------------------------- klines
    def klines(
        self,
        symbol: str,
        interval: str | None = None,
        limit: int | None = None,
        refresh: bool = False,
    ) -> list[Candle]:
        symbol = symbol.upper()
        interval = interval or str(self.cfg.get("market.primary_interval", "Min5"))
        limit = int(limit or self.cfg.get("market.candle_limit", 400))
        key = (symbol, interval)
        cached = self._klines.get(key)
        if cached and not refresh and time.time() - cached[0] < self.cache_seconds:
            return cached[1][-limit:]
        try:
            candles = self.client.klines(symbol, interval=interval, limit=limit)
        except MexcFuturesError as exc:
            if cached:
                log.warning("kline refresh failed for %s %s (using cache): %s", symbol, interval, exc)
                return cached[1][-limit:]
            log.warning("kline fetch failed for %s %s: %s", symbol, interval, exc)
            return []
        self._klines[key] = (time.time(), candles)
        return candles[-limit:]

    def history(
        self,
        symbol: str,
        interval: str = "Min5",
        days: int = 30,
        page: int = 1500,
    ) -> list[Candle]:
        """Fetch a long kline history by walking backwards in windows."""
        symbol = symbol.upper()
        seconds = interval_seconds(interval)
        end = int(time.time())
        start = end - int(days * 86_400)
        collected: dict[int, Candle] = {}
        cursor_end = end
        guard = 0
        while cursor_end > start and guard < 400:
            guard += 1
            cursor_start = max(start, cursor_end - seconds * page)
            try:
                chunk = self.client.klines(
                    symbol, interval=interval, limit=page,
                    start=cursor_start, end=cursor_end,
                )
            except MexcFuturesError as exc:
                log.warning("history chunk failed %s %s: %s", symbol, interval, exc)
                break
            if not chunk:
                break
            for candle in chunk:
                collected[candle.ts] = candle
            # candle timestamps are milliseconds; the kline window arguments are seconds
            earliest = min(c.ts for c in chunk) / 1000.0
            if earliest >= cursor_end:
                break
            cursor_end = int(earliest) - seconds
        out = [collected[k] for k in sorted(collected)]
        return out

    # ---------------------------------------------------------------- extras
    def depth(self, symbol: str, limit: int = 20) -> OrderBook | None:
        try:
            return self.client.depth(symbol, limit=limit)
        except MexcFuturesError as exc:
            log.debug("depth failed %s: %s", symbol, exc)
            return None

    def funding(self, symbol: str, ttl: float = 60.0) -> FundingInfo | None:
        symbol = symbol.upper()
        cached = self._funding.get(symbol)
        if cached and time.time() - cached[0] < ttl:
            return cached[1]
        try:
            info = self.client.funding_rate(symbol)
        except MexcFuturesError as exc:
            log.debug("funding failed %s: %s", symbol, exc)
            return cached[1] if cached else None
        self._funding[symbol] = (time.time(), info)
        return info

    def oi_change_pct(self, symbol: str, ticker: Ticker) -> float:
        """Open-interest change since the previous observation.

        One snapshot cannot produce a change, so the first call records the
        value and returns ``0``.  The live loop samples every few seconds and
        the scanner uses the accumulated window.
        """
        symbol = symbol.upper()
        prev = self._hold_vol.get(symbol)
        self._hold_vol[symbol] = (time.time(), ticker.hold_vol)
        if not prev or prev[1] <= 0:
            return 0.0
        return (ticker.hold_vol - prev[1]) / prev[1] * 100.0

    def snapshot(self, symbol: str, depth: bool = True) -> dict[str, Any]:
        """Everything the analysis layer needs for one symbol."""
        contract = self.contract(symbol)
        if contract is None:
            raise ValueError(f"unknown contract {symbol}")
        primary = str(self.cfg.get("market.primary_interval", "Min5"))
        htf = str(self.cfg.get("market.htf_interval", "Min15"))
        fast = str(self.cfg.get("market.fast_interval", "Min1"))
        limit = int(self.cfg.get("market.candle_limit", 400))
        ticker = self.ticker(symbol)
        if ticker is None:
            raise ValueError(f"no ticker for {symbol}")
        candles = {
            primary: self.klines(symbol, primary, limit, refresh=True),
            htf: self.klines(symbol, htf, limit, refresh=True),
            fast: self.klines(symbol, fast, limit, refresh=True),
        }
        return {
            "contract": contract,
            "ticker": ticker,
            "candles": candles,
            "orderbook": self.depth(symbol) if depth else None,
            "funding": self.funding(symbol),
            "oi_change_pct": self.oi_change_pct(symbol, ticker),
        }

    def warm(self, symbols: Iterable[str]) -> None:
        for symbol in symbols:
            try:
                self.ticker(symbol)
                self.klines(symbol, None, None, refresh=True)
            except Exception as exc:  # never break the loop for one symbol
                log.debug("warm failed %s: %s", symbol, exc)


__all__ = ["MarketData", "DEFAULT_NON_CRYPTO"]
