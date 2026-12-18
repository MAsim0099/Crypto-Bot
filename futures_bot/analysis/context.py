"""Build a complete :class:`MarketState` for one symbol."""
from __future__ import annotations

import logging
from typing import Optional

from ..models import Candle, MarketState, NewsView, now_ms
from ..news import NewsEngine
from ..exchange.market import MarketData
from ..util import interval_seconds
from . import indicators, patterns, regime as regime_mod
from .structure import analyze as analyze_structure

log = logging.getLogger("futures.context")


class ContextBuilder:
    def __init__(self, market: MarketData, news: NewsEngine, config):
        self.market = market
        self.news = news
        self.cfg = config
        self.min_history = int(config.get("strategy.min_history_bars", 120))
        self.primary = str(config.get("market.primary_interval", "Min5"))

    def build(
        self,
        symbol: str,
        news_view: Optional[NewsView] = None,
        deep: bool = True,
    ) -> Optional[MarketState]:
        symbol = symbol.upper()
        contract = self.market.contract(symbol)
        if contract is None:
            return None
        try:
            snap = self.market.snapshot(symbol, depth=deep)
        except Exception as exc:
            log.debug("snapshot failed %s: %s", symbol, exc)
            return None

        raw_primary = snap["candles"].get(self.primary) or []
        primary = self._closed_bars(raw_primary, self.primary, self.min_history)
        if len(primary) < self.min_history:
            log.debug("%s: only %d candles, need %d", symbol, len(primary), self.min_history)
            return None

        ind = indicators.compute(primary)
        if not ind:
            return None
        structure = analyze_structure(primary, ind={"atr14": ind.get("atr14", [])})
        pats = patterns.detect(primary)
        pat_bias = patterns.bias(pats)

        news_view = news_view or self.news.snapshot()
        shock, shock_reason = self.news.shock() if news_view.count else (False, "")
        news_view.macro_view = self.news.macro()

        htf_trend, htf_structure = self._htf(snap["candles"], symbol)
        fast_trend = self._fast(snap["candles"], symbol)
        ticker = snap["ticker"]
        atr_pct = 0.0
        atr_series = ind.get("atr_pct") or []
        if atr_series and atr_series[-1] is not None:
            atr_pct = float(atr_series[-1])

        reg = regime_mod.detect(
            primary,
            structure,
            spread_bps=ticker.spread_bps(),
            atr_pct=atr_pct,
            min_atr_pct=float(self.cfg.get("market.min_atr_pct", 0.12)),
            max_atr_pct=float(self.cfg.get("market.max_atr_pct", 9.0)),
            max_spread_bps=float(self.cfg.get("market.max_spread_bps", 18)),
            news_risk=news_view.combined(),
            fear_greed=news_view.macro_view.fear_greed,
            ind=ind,
        )

        data_age = 0.0
        if raw_primary:
            data_age = max(0.0, (now_ms() - raw_primary[-1].ts) / 1000.0)

        candles_map = dict(snap["candles"])
        candles_map[self.primary] = primary

        state = MarketState(
            symbol=symbol,
            contract=contract,
            ticker=ticker,
            candles=candles_map,
            primary_interval=self.primary,
            ind=ind,
            regime=reg.label,
            regime_strength=reg.trend_strength,
            structure=structure.to_dict(),
            patterns=[p.name for p in pats],
            orderbook=snap["orderbook"],
            funding=snap["funding"],
            oi_change_pct=snap["oi_change_pct"],
            news=news_view,
            ts=now_ms(),
            data_age_sec=data_age,
            extra={
                "structure": structure,
                "htf_structure": htf_structure,
                "htf_trend": htf_trend,
                "fast_trend": fast_trend,
                "pattern_bias": pat_bias,
                "pattern_names": [p.name for p in pats],
                "patterns": pats,
                "regime": reg,
                "regime_obj": reg,
                "ind_snapshot": indicators.snapshot(ind),
                "news_shock": shock,
                "news_shock_reason": shock_reason,
                "quote": self.cfg.get("exchange.quote_asset", "USDT"),
                "fear_greed": news_view.macro_view.fear_greed,
            },
        )
        return state

    # ------------------------------------------------------------------ mtf
    @staticmethod
    def _closed_bars(candles: list[Candle], interval: str, min_keep: int) -> list[Candle]:
        """Drop a currently forming bar when enough closed bars precede it."""
        if len(candles) <= min_keep:
            return candles
        step_ms = interval_seconds(interval) * 1000
        if step_ms > 0 and 0 <= (now_ms() - candles[-1].ts) < step_ms:
            return candles[:-1]
        return candles

    def _htf(self, candles: dict, symbol: str) -> tuple[float, object | None]:
        htf_key = str(self.cfg.get("market.htf_interval", "Min15"))
        raw_htf = candles.get(htf_key) or []
        htf = self._closed_bars(raw_htf, htf_key, 60)
        if len(htf) < 60:
            return 0.0, None
        htf_ind = indicators.compute(htf)
        htf_structure = analyze_structure(htf, ind={"atr14": htf_ind.get("atr14", [])})
        trend = indicators.trend_score(htf_ind, htf)
        blended = max(-1.0, min(1.0, trend * 0.65 + htf_structure.bias * 0.35))
        return blended, htf_structure

    def _fast(self, candles: dict, symbol: str) -> float:
        key = str(self.cfg.get("market.fast_interval", "Min1"))
        raw_fast = candles.get(key) or []
        fast = self._closed_bars(raw_fast, key, 30)
        if len(fast) < 30:
            return 0.0
        fast_ind = indicators.compute(fast)
        return indicators.momentum_score(fast_ind)


__all__ = ["ContextBuilder"]
