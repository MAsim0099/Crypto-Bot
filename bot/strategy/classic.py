"""The trading schools.

Each class answers one question:

    trend          "is there a durable direction?"
    momentum       "is the move accelerating?"
    mean_reversion "has price stretched too far from fair value?"
    breakout       "is price escaping a well-defined range?"
    volume         "is real money behind this move?"

Together they form the ensemble.  None of them is allowed to open a trade on
its own - conviction has to be broad, which is how you avoid curve-fitted
single-indicator systems.
"""
from __future__ import annotations

import math

from ..models import MarketContext, Vote, clamp
from .base import BaseStrategy, atr_pct, norm, squash


class TrendStrategy(BaseStrategy):
    name = "trend"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        ema20 = ctx.last("ema20")
        ema50 = ctx.last("ema50")
        ema200 = ctx.last("ema200")
        adx = ctx.last("adx14")
        pdi = ctx.last("pdi")
        mdi = ctx.last("mdi")
        slope = ctx.last("lr_slope")
        r2 = ctx.last("lr_r2")
        st_dir = ctx.last("st_dir")
        price = ctx.price

        if ema20 is None or ema50 is None or price <= 0:
            return None

        parts: list[tuple[float, float]] = []
        notes: list[str] = []

        # 1. moving average stack
        stack = 0.0
        if ema200 is not None:
            if ema20 > ema50 > ema200 and price > ema20:
                stack = 1.0
                notes.append("EMA stack bullish")
            elif ema20 < ema50 < ema200 and price < ema20:
                stack = -1.0
                notes.append("EMA stack bearish")
            elif ema20 > ema50:
                stack = 0.4
                notes.append("short-term EMAs turning up")
            elif ema20 < ema50:
                stack = -0.4
                notes.append("short-term EMAs turning down")
        else:
            stack = 1.0 if ema20 > ema50 else -1.0
        parts.append((stack, 1.2))

        # 2. directional index
        if adx is not None and pdi is not None and mdi is not None and adx > 15:
            di_score = clamp((pdi - mdi) / 25.0)
            strength = min(1.0, adx / 35.0)
            parts.append((di_score * strength, 1.0))
            if adx >= 25:
                notes.append(f"ADX {adx:.0f} trending")

        # 3. regression quality: direction x how linear the move is
        if slope is not None:
            slope_pct = slope / price * 100.0 if price else 0.0
            quality = r2 if r2 is not None else 0.4
            parts.append((squash(slope_pct, 0.08) * (0.4 + 0.6 * quality), 0.9))

        # 4. supertrend
        if st_dir is not None:
            parts.append((st_dir * 0.8, 0.7))
            notes.append("Supertrend up" if st_dir > 0 else "Supertrend down")

        score = _weighted(parts)
        return self.vote(score, 1.0, "; ".join(notes) or "no clear trend")


class MomentumStrategy(BaseStrategy):
    name = "momentum"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        rsi = ctx.last("rsi14")
        hist = ctx.last("macd_hist")
        hist_prev = _prev(ctx.ind.get("macd_hist"))
        roc = ctx.last("roc10")
        stoch_k = ctx.last("stoch_k")
        stoch_d = ctx.last("stoch_d")
        cci = ctx.last("cci")
        atr_p = atr_pct(ctx)

        if rsi is None:
            return None

        parts: list[tuple[float, float]] = []
        notes: list[str] = []

        # RSI: 50 is neutral, 30/70 are exhaustion, not automatic reversals
        rsi_score = clamp((rsi - 50.0) / 22.0)
        if rsi > 70:
            rsi_score *= 0.6          # overbought: fade the signal a bit
        elif rsi < 30:
            rsi_score *= 0.6
        parts.append((rsi_score, 1.1))
        if rsi >= 65:
            notes.append(f"RSI {rsi:.0f} strong")
        elif rsi <= 35:
            notes.append(f"RSI {rsi:.0f} weak")

        # MACD histogram, scaled by volatility so it is comparable across coins
        if hist is not None:
            scale = max(atr_p * 0.12, 1e-9)
            macd_score = squash(hist / (ctx.price * scale / 100.0 if ctx.price else 1), 1.0)
            macd_score = squash(hist / max(ctx.price * atr_p / 100.0 * 0.25, 1e-12), 1.0)
            if hist_prev is not None:
                macd_score = macd_score * 0.7 + (0.3 if hist > hist_prev else -0.3)
            parts.append((clamp(macd_score), 1.0))
            notes.append("MACD rising" if hist_prev is not None and hist > hist_prev else "MACD fading")

        # rate of change
        if roc is not None:
            parts.append((squash(roc, max(atr_p * 1.5, 0.2)), 0.9))

        # stochastic cross
        if stoch_k is not None and stoch_d is not None:
            cross = 0.0
            if stoch_k > stoch_d:
                cross += 0.6
            else:
                cross -= 0.6
            cross += (stoch_k - 50.0) / 100.0
            parts.append((clamp(cross), 0.6))

        # CCI
        if cci is not None:
            parts.append((clamp(cci / 180.0), 0.5))

        score = _weighted(parts)
        return self.vote(score, 1.0, "; ".join(notes) or "momentum neutral")


class MeanReversionStrategy(BaseStrategy):
    name = "mean_reversion"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        pctb = ctx.last("bb_pctb")
        z = ctx.last("zscore")
        rsi = ctx.last("rsi14")
        willr = ctx.last("willr")
        mid = ctx.last("bb_mid")
        if pctb is None or mid is None:
            return None

        parts: list[tuple[float, float]] = []
        notes: list[str] = []

        # percent-b: 0 at lower band, 1 at upper band -> contrarian
        parts.append((clamp((0.5 - pctb) * 2.2), 1.2))
        if pctb < 0.05:
            notes.append("price at lower band")
        elif pctb > 0.95:
            notes.append("price at upper band")

        if z is not None:
            parts.append((clamp(-z / 2.0), 1.0))
            if abs(z) > 2:
                notes.append(f"z-score {z:+.1f} stretched")

        if rsi is not None:
            parts.append((clamp((50.0 - rsi) / 25.0), 0.8))

        if willr is not None:
            parts.append((clamp((-50.0 - willr) / 40.0), 0.5))

        score = _weighted(parts)

        # In a strong trend, fading is dangerous: damp it hard.
        if ctx.regime in ("trend_up", "trend_down"):
            score *= 0.35
            notes.append("trend regime, fading damped")

        return self.vote(score, 1.0, "; ".join(notes) or "inside the bands")


class BreakoutStrategy(BaseStrategy):
    name = "breakout"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        dc_up = ctx.last("dc_up")
        dc_lo = ctx.last("dc_lo")
        dc_mid = ctx.last("dc_mid")
        vol_ratio = ctx.last("vol_ratio")
        bbw = ctx.last("bb_width")
        price = ctx.price
        atr_p = atr_pct(ctx)

        if dc_up is None or dc_lo is None or price <= 0:
            return None

        parts: list[tuple[float, float]] = []
        notes: list[str] = []

        width = max(dc_up - dc_lo, 1e-12)
        pos = (price - dc_lo) / width          # 0 = bottom, 1 = top of channel

        # a genuine breakout needs to clear the prior high/low, not just touch it
        if price > dc_up:
            parts.append((1.0, 1.5))
            notes.append("broke 20-bar high")
        elif price < dc_lo:
            parts.append((-1.0, 1.5))
            notes.append("broke 20-bar low")
        else:
            # inside the channel: mild bias only
            parts.append((clamp((pos - 0.5) * 0.9), 0.6))

        # volume confirmation is what separates a breakout from a fake-out
        if vol_ratio is not None:
            conf = clamp((vol_ratio - 1.0) / 1.5, 0.0, 1.0)
            if price > dc_up:
                parts.append((conf, 1.0))
            elif price < dc_lo:
                parts.append((-conf, 1.0))
            if vol_ratio > 1.8:
                notes.append(f"volume x{vol_ratio:.1f}")

        # compressed bands = energy stored for a move (direction unknown)
        if bbw is not None and atr_p > 0:
            bbw_rank = _rank(ctx.ind.get("bb_width"))
            if bbw_rank is not None and bbw_rank < 20:
                notes.append("volatility squeeze")

        score = _weighted(parts)
        return self.vote(score, 1.0, "; ".join(notes) or "inside channel")


class VolumeStrategy(BaseStrategy):
    name = "volume"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        obv_slope = ctx.last("obv_slope")
        vol_ratio = ctx.last("vol_ratio")
        vwap = ctx.last("vwap20")
        price = ctx.price
        candles = ctx.candles

        if not candles or price <= 0:
            return None

        parts: list[tuple[float, float]] = []
        notes: list[str] = []

        # On-balance-volume trend: is accumulation or distribution happening?
        if obv_slope is not None:
            parts.append((squash(obv_slope, 0.35), 1.2))
            if obv_slope > 0.15:
                notes.append("OBV accumulating")
            elif obv_slope < -0.15:
                notes.append("OBV distributing")

        # volume weighted by candle direction
        if vol_ratio is not None and len(candles) >= 2:
            body = candles[-1].close - candles[-1].open
            direction = 1.0 if body > 0 else -1.0 if body < 0 else 0.0
            surge = clamp((vol_ratio - 1.0) / 1.5, 0.0, 1.0)
            parts.append((direction * surge, 0.8))

        # above/below VWAP = institutions' average price
        if vwap is not None:
            dist = (price - vwap) / vwap * 100.0 if vwap else 0.0
            parts.append((squash(dist, max(atr_pct(ctx) * 0.8, 0.15)), 0.9))
            notes.append("above VWAP" if dist > 0 else "below VWAP")

        score = _weighted(parts)
        return self.vote(score, 1.0, "; ".join(notes) or "volume neutral")


class HtfTrendStrategy(BaseStrategy):
    """Higher timeframe trend filter. Deliberately blunt: it only says up/down."""

    name = "htf"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        if ctx.htf_trend == 0.0:
            return None
        direction = "up" if ctx.htf_trend > 0 else "down"
        return self.vote(
            clamp(ctx.htf_trend),
            1.0,
            f"higher timeframe trend {direction} ({ctx.htf_trend:+.2f})",
        )


class SentimentStrategy(BaseStrategy):
    name = "sentiment"

    def evaluate(self, ctx: MarketContext) -> Vote | None:
        if ctx.sentiment == 0.0:
            return self.vote(0.0, 1.0, "no news signal")
        label = "positive" if ctx.sentiment > 0 else "negative"
        return self.vote(
            clamp(ctx.sentiment * 0.9),
            1.0,
            f"news sentiment {label} ({ctx.sentiment:+.2f})",
        )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _weighted(parts: list[tuple[float, float]]) -> float:
    total_w = sum(w for _, w in parts)
    if total_w <= 0:
        return 0.0
    return clamp(sum(s * w for s, w in parts) / total_w)


def _prev(series: list | None) -> float | None:
    if not series or len(series) < 2:
        return None
    return series[-2]


def _rank(series: list | None, window: int = 120) -> float | None:
    if not series:
        return None
    clean = [v for v in series[-window:] if v is not None]
    if len(clean) < 10:
        return None
    latest = clean[-1]
    return 100.0 * sum(1 for v in clean if v < latest) / len(clean)
