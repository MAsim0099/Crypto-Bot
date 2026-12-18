"""Turn raw candles into a MarketContext: indicators + market regime.

The regime classifier is what lets the bot behave differently in a trending
market, a range, or a violent sell-off.  It is the closest thing to a human
"reading the tape" that we can express in code.
"""
from __future__ import annotations

from typing import Any, Sequence

from . import indicators as ta
from .models import Candle, MarketContext, clamp


def _pct_change(series: Sequence[float], lookback: int) -> float:
    if len(series) <= lookback or series[-1 - lookback] == 0:
        return 0.0
    return (series[-1] - series[-1 - lookback]) / series[-1 - lookback] * 100.0


def build_context(
    symbol: str,
    candles: list[Candle],
    sentiment: float = 0.0,
    htf_factor: int = 8,
) -> MarketContext:
    """Compute the full indicator bundle for one symbol."""
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    volumes = [c.volume for c in candles]

    ema20 = ta.ema(closes, 20)
    ema50 = ta.ema(closes, 50)
    ema200 = ta.ema(closes, 200)
    ema9 = ta.ema(closes, 9)
    rsi14 = ta.rsi(closes, 14)
    rsi7 = ta.rsi(closes, 7)
    macd_line, macd_sig, macd_hist = ta.macd(closes)
    atr14 = ta.atr(candles, 14)
    bb_mid, bb_up, bb_lo, bb_width, bb_pctb = ta.bollinger(closes, 20, 2.0)
    adx14, pdi, mdi = ta.adx(candles, 14)
    stoch_k, stoch_d = ta.stochastic(candles, 14, 3)
    roc10 = ta.roc(closes, 10)
    obv_series = ta.obv(candles)
    obv_slope = ta.slope(obv_series, 10)
    vwap20 = ta.vwap(candles, 20)
    dc_up, dc_lo, dc_mid = ta.donchian(candles, 20)
    zs = ta.zscore(closes, 20)
    rvol = ta.realized_vol(closes, 20)
    st_line, st_dir = ta.supertrend(candles, 10, 3.0)
    lr_slope, lr_r2 = ta.linreg(closes, 20)
    chand = ta.chandelier_exit(candles, 22, 3.0)
    vol_ratio = ta.volume_ratio(candles, 20)
    cci20 = ta.cci(candles, 20)
    willr = ta.williams_r(candles, 14)
    kc_mid, kc_up, kc_lo = ta.keltner(candles, 20, 2.0)

    ind: dict[str, Any] = {
        "ema9": ema9,
        "ema20": ema20,
        "ema50": ema50,
        "ema200": ema200,
        "rsi14": rsi14,
        "rsi7": rsi7,
        "macd": macd_line,
        "macd_signal": macd_sig,
        "macd_hist": macd_hist,
        "atr14": atr14,
        "bb_mid": bb_mid,
        "bb_up": bb_up,
        "bb_lo": bb_lo,
        "bb_width": bb_width,
        "bb_pctb": bb_pctb,
        "adx14": adx14,
        "pdi": pdi,
        "mdi": mdi,
        "stoch_k": stoch_k,
        "stoch_d": stoch_d,
        "roc10": roc10,
        "obv": obv_series,
        "obv_slope": obv_slope,
        "vwap20": vwap20,
        "dc_up": dc_up,
        "dc_lo": dc_lo,
        "dc_mid": dc_mid,
        "zscore": zs,
        "rvol": rvol,
        "st_line": st_line,
        "st_dir": st_dir,
        "lr_slope": lr_slope,
        "lr_r2": lr_r2,
        "chandelier": chand,
        "vol_ratio": vol_ratio,
        "cci": cci20,
        "willr": willr,
        "kc_up": kc_up,
        "kc_lo": kc_lo,
    }

    price = closes[-1] if closes else 0.0
    regime, strength = classify_regime(ind, closes)
    htf = higher_tf_trend(candles, htf_factor)

    return MarketContext(
        symbol=symbol,
        candles=candles,
        ind=ind,
        price=price,
        ts=candles[-1].ts if candles else 0,
        regime=regime,
        regime_strength=strength,
        sentiment=sentiment,
        htf_trend=htf,
    )


def _resample(candles: list[Candle], factor: int) -> list[Candle]:
    """Aggregate *factor* base bars into one higher-timeframe bar."""
    if factor < 2:
        return candles
    out: list[Candle] = []
    n = len(candles)
    for i in range(0, n - factor + 1, factor):
        group = candles[i : i + factor]
        out.append(
            Candle(
                ts=group[0].ts,
                open=group[0].open,
                high=max(c.high for c in group),
                low=min(c.low for c in group),
                close=group[-1].close,
                volume=sum(c.volume for c in group),
            )
        )
    return out


def higher_tf_trend(candles: list[Candle], factor: int = 8) -> float:
    """Trend of the next timeframe up, in [-1, 1].

    This is the single most important filter for a long-only spot bot: buying
    short-term strength while the higher timeframe is falling is how retail
    accounts bleed.  We resample the same candles (no extra API call) so the
    live engine and the backtester see identical numbers.
    """
    rs = _resample(candles, factor)
    if len(rs) < 12:
        return 0.0
    closes = [c.close for c in rs]
    fast = ta.ema(closes, 5)
    slow = ta.ema(closes, 10)
    if fast[-1] is None or slow[-1] is None:
        return 0.0

    score = 0.0
    score += 0.6 if fast[-1] > slow[-1] else -0.6
    score += 0.4 if closes[-1] > slow[-1] else -0.4
    if len(fast) >= 4 and fast[-4] is not None:
        score += 0.5 if fast[-1] > fast[-4] else -0.5
    return clamp(score / 1.5)


def classify_regime(ind: dict[str, Any], closes: Sequence[float]) -> tuple[str, float]:
    """Return (regime, strength 0..1)."""
    adx = ind["adx14"][-1] if ind["adx14"] else None
    ema20 = ind["ema20"][-1] if ind["ema20"] else None
    ema50 = ind["ema50"][-1] if ind["ema50"] else None
    ema200 = ind["ema200"][-1] if ind["ema200"] else None
    bbw = ind["bb_width"][-1] if ind["bb_width"] else None
    rvol = ind["rvol"][-1] if ind["rvol"] else None
    lr_r2 = ind["lr_r2"][-1] if ind["lr_r2"] else None

    if not closes or adx is None:
        return "neutral", 0.0

    price = closes[-1]

    # volatility first: violent tape overrides everything
    bbw_rank = ta.percentile_rank(ind["bb_width"], 120)
    rvol_rank = ta.percentile_rank(ind["rvol"], 120)
    vol_hot = (bbw_rank is not None and bbw_rank > 90) or (
        rvol_rank is not None and rvol_rank > 90
    )
    if vol_hot and adx < 32:
        return "high_vol", 0.8

    aligned_up = (
        ema20 is not None
        and ema50 is not None
        and ema200 is not None
        and ema20 > ema50 > ema200
        and price > ema20
    )
    aligned_down = (
        ema20 is not None
        and ema50 is not None
        and ema200 is not None
        and ema20 < ema50 < ema200
        and price < ema20
    )
    strong_trend = adx >= 22 and (lr_r2 is None or lr_r2 >= 0.45)

    if aligned_up and strong_trend:
        return "trend_up", min(1.0, (adx / 40.0) + (lr_r2 or 0.0) * 0.3)
    if aligned_down and strong_trend:
        return "trend_down", min(1.0, (adx / 40.0) + (lr_r2 or 0.0) * 0.3)

    # quiet, compressed market -> mean reversion is the right tool
    if adx < 20 and (bbw_rank is None or bbw_rank < 55):
        return "range", min(1.0, (20.0 - adx) / 20.0 + 0.2)

    return "neutral", 0.3
