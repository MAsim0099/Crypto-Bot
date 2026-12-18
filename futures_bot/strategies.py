"""Independently testable scalping strategies + a regime-aware selector.

Each strategy returns a :class:`StrategySignal` (or ``None``) with a side, a
0..1 quality score, an ATR-based stop and an expected reward:risk.  The
selector combines them with the agent ensemble and refuses contradictions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .agents.central import Ensemble
from .analysis import indicators
from .models import Candle, MarketState, StrategySignal, clamp


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _snap(state: MarketState) -> dict[str, Any]:
    return state.extra.get("ind_snapshot") or indicators.snapshot(state.ind)


def _stop_pct(state: MarketState, cfg, atr_mult: float | None = None) -> float:
    snap = _snap(state)
    atr_pct = float(snap.get("atr_pct") or 0.0)
    mult = atr_mult if atr_mult is not None else float(cfg.get("strategy.atr_stop_mult", 1.5))
    lo = float(cfg.get("strategy.min_stop_pct", 0.12))
    hi = float(cfg.get("strategy.max_stop_pct", 1.30))
    return clamp(atr_pct * mult if atr_pct > 0 else 0.35, lo, hi)


def _build_signal(
    state: MarketState,
    cfg,
    name: str,
    side: str,
    strength: float,
    reasons: Sequence[str],
    stop_mult: float | None = None,
    rr: float | None = None,
) -> StrategySignal:
    stop = _stop_pct(state, cfg, stop_mult)
    reward = float(rr if rr is not None else cfg.get("strategy.take_profit_r", 1.7))
    return StrategySignal(
        strategy=name,
        side=side,
        score=clamp(strength, 0.0, 1.0),
        confidence=clamp(0.35 + 0.55 * strength, 0.0, 0.95),
        stop_pct=stop,
        reward_risk=max(1.0, reward),
        reasons=list(reasons)[:6],
        ts=state.ts,
    )


def _regime_mult(state: MarketState, tags: set[str]) -> float:
    reg = state.extra.get("regime")
    if reg is None:
        return 0.85
    hints = getattr(reg, "hints", set())
    return 1.0 if tags & hints else 0.72


def _htf_allows(state: MarketState, side: str, max_against: float = 0.25) -> bool:
    htf = float(state.extra.get("htf_trend", 0.0))
    if side == "LONG" and htf < -max_against:
        return False
    if side == "SHORT" and htf > max_against:
        return False
    return True


def _candle_confirms(candles: Sequence[Candle], side: str) -> bool:
    if not candles:
        return False
    c = candles[-1]
    rng = max(1e-12, c.high - c.low)
    pos = (c.close - c.low) / rng
    if side == "LONG":
        return c.close > c.open or (pos >= 0.55 and (c.close - c.low) > 1.5 * abs(c.close - c.open))
    return c.close < c.open or (pos <= 0.45 and (c.high - c.close) > 1.5 * abs(c.close - c.open))


class Strategy:
    name = "base"
    tags: set[str] = set()

    def __init__(self, config):
        self.cfg = config

    def evaluate(self, state: MarketState) -> Optional[StrategySignal]:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------
# strategies
# ---------------------------------------------------------------------------
class TrendPullback(Strategy):
    name = "trend_pullback"
    tags = {"trend", "pullback", "smc"}

    def evaluate(self, state):
        s = _snap(state)
        stack, rsi = s.get("ema_stack"), s.get("rsi14")
        price, e21 = s.get("close"), s.get("ema21")
        adx = s.get("adx14") or 0.0
        htf = float(state.extra.get("htf_trend", 0.0))
        er = s.get("er20")
        if er is not None and er < 0.14:
            return None
        if not (stack in {"bull", "bear"} and price and e21 and rsi is not None and adx >= 20):
            return None
        side = "LONG" if stack == "bull" else "SHORT"
        if not _htf_allows(state, side, 0.20):
            return None
        distance = abs(price - e21) / price * 100.0
        atr_pct = float(s.get("atr_pct") or 0.4)
        # a pullback is close to the mean, not extended away from it
        if distance > max(0.6, atr_pct * 1.8):
            return None
        if side == "LONG" and not (38 <= rsi <= 64):
            return None
        if side == "SHORT" and not (36 <= rsi <= 62):
            return None
        if not _candle_confirms(state.primary, side):
            return None
        fast = float(state.extra.get("fast_trend", 0.0))
        if side == "LONG" and fast < -0.25:
            return None
        if side == "SHORT" and fast > 0.25:
            return None
        strength = 0.42 + min(0.22, adx / 180.0) + min(0.14, abs(htf) * 0.2)
        if (side == "LONG" and price > e21) or (side == "SHORT" and price < e21):
            strength += 0.05
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"{side} EMA stack", f"pullback to EMA21 ({distance:.2f}% away)",
             f"RSI {rsi:.1f}", f"ADX {adx:.1f}", f"HTF trend {htf:+.2f}"],
        )


class MomentumBreakout(Strategy):
    name = "momentum_breakout"
    tags = {"breakout", "momentum", "trend"}

    def evaluate(self, state):
        s = _snap(state)
        ind = state.ind
        price = s.get("close")
        upper, lower = s.get("dc_upper"), s.get("dc_lower")
        prev_upper = _prev(ind.get("dc_upper"))
        prev_lower = _prev(ind.get("dc_lower"))
        ratio = s.get("volume_ratio") or 0.0
        hist = s.get("macd_hist")
        adx = s.get("adx14") or 0.0
        er = s.get("er20")
        if er is not None and er < 0.15:
            return None
        if not (price and prev_upper and prev_lower and hist is not None and adx >= 18):
            return None
        side = ""
        if price > prev_upper and hist > 0 and ratio >= 1.25:
            side = "LONG"
        elif price < prev_lower and hist < 0 and ratio >= 1.25:
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.20):
            return None
        candles = state.primary
        if candles:
            c = candles[-1]
            rng = max(1e-12, c.high - c.low)
            pos = (c.close - c.low) / rng
            if side == "LONG" and (c.close <= c.open or pos < 0.60):
                return None
            if side == "SHORT" and (c.close >= c.open or pos > 0.40):
                return None
        atr_pct = float(s.get("atr_pct") or 0.4)
        hist_norm = abs(hist) / max(price * (atr_pct / 100.0) * 0.25, 1e-12)
        strength = 0.45 + min(0.25, (ratio - 1.0) * 0.22) + min(0.15, hist_norm * 0.15)
        strength *= _regime_mult(state, self.tags)
        level = prev_upper if side == "LONG" else prev_lower
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"{side} break of 20-bar range ({level:.6g})",
             f"volume {ratio:.2f}x average", "MACD confirms"],
            stop_mult=1.5,
        )


class BreakoutRetest(Strategy):
    name = "breakout_retest"
    tags = {"breakout", "trend", "support_resistance"}

    def evaluate(self, state):
        candles: Sequence[Candle] = state.primary
        if len(candles) < 30:
            return None
        s = _snap(state)
        price = candles[-1].close
        atr = float(s.get("atr14") or 0.0)
        ratio = s.get("volume_ratio")
        if not atr or (ratio is not None and ratio < 0.85):
            return None
        highs = [c.high for c in candles[-25:-1]]
        lows = [c.low for c in candles[-25:-1]]
        res, sup = max(highs[:-1]), min(lows[:-1])
        recent = candles[-6:-1]
        broke_up = any(c.close > res for c in recent)
        broke_down = any(c.close < sup for c in recent)
        side = ""
        if broke_up and abs(price - res) <= atr * 0.7 and price >= res - atr * 0.2:
            side = "LONG"
        elif broke_down and abs(price - sup) <= atr * 0.7 and price <= sup + atr * 0.2:
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.20) or not _candle_confirms(candles, side):
            return None
        strength = 0.48 * _regime_mult(state, self.tags) + 0.08
        level = res if side == "LONG" else sup
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"{side} retest of broken level {level:.6g}",
             "break held on the retest"],
            stop_mult=1.4,
        )


class MeanReversion(Strategy):
    name = "mean_reversion"
    tags = {"mean_reversion", "range", "support_resistance"}

    def evaluate(self, state):
        reg = state.extra.get("regime")
        if reg is not None and getattr(reg, "label", "") not in {"range", "volatile"}:
            return None
        s = _snap(state)
        rsi, pct_b = s.get("rsi14"), s.get("bb_pct_b")
        price, mid = s.get("close"), s.get("bb_mid")
        adx = s.get("adx14") or 0.0
        if rsi is None or pct_b is None or not price or not mid or adx >= 30:
            return None
        side = ""
        if rsi <= 30 and pct_b <= 0.12:
            side = "LONG"
        elif rsi >= 70 and pct_b >= 0.88:
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.35) or not _candle_confirms(state.primary, side):
            return None
        stretch = abs(price - mid) / price * 100.0
        strength = 0.40 + min(0.22, stretch / 2.0) + min(0.12, abs(rsi - 50) / 100.0)
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"RSI overextended ({rsi:.1f})", f"Bollinger %B {pct_b:.2f}",
             f"stretched {stretch:.2f}% from mean"],
            stop_mult=1.7, rr=float(self.cfg.get("strategy.take_profit_r", 1.7)),
        )


class LiquiditySweep(Strategy):
    name = "liquidity_sweep"
    tags = {"liquidity_sweep", "reversal", "smc", "range"}

    def evaluate(self, state):
        st = state.extra.get("structure")
        if st is None or not getattr(st, "sweep", ""):
            return None
        side = "LONG" if st.sweep == "bullish" else "SHORT"
        if not _htf_allows(state, side, 0.25):
            return None
        s = _snap(state)
        er = s.get("er20")
        if er is not None and er < 0.12:
            return None
        stack = s.get("ema_stack")
        mss = getattr(st, "mss", "")
        if side == "LONG" and stack == "bear" and mss != "bullish":
            return None
        if side == "SHORT" and stack == "bull" and mss != "bearish":
            return None
        if not _candle_confirms(state.primary, side):
            return None
        ratio = s.get("volume_ratio")
        if ratio is not None and ratio < 0.90:
            return None
        fast = float(state.extra.get("fast_trend", 0.0))
        if side == "LONG" and fast < -0.25:
            return None
        if side == "SHORT" and fast > 0.25:
            return None
        strength = 0.46 + 0.08 * bool(getattr(st, "equal_highs", [])) + 0.08 * bool(getattr(st, "equal_lows", []))
        if mss == ("bullish" if side == "LONG" else "bearish"):
            strength += 0.08
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"{side} liquidity sweep", "price reclaimed the swept level"],
            stop_mult=1.5,
        )


class Reversal(Strategy):
    name = "reversal"
    tags = {"reversal", "mean_reversion", "structure"}

    def evaluate(self, state):
        st = state.extra.get("structure")
        if st is None:
            return None
        div = indicators.rsi_divergence(state.primary, state.ind.get("rsi14", []))
        side = ""
        if st.mss == "bullish" or div == "bullish":
            side = "LONG"
        elif st.mss == "bearish" or div == "bearish":
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.35) or not _candle_confirms(state.primary, side):
            return None
        if not st.mss and not st.sweep:
            return None
        strength = 0.38
        reasons = []
        if st.mss:
            strength += 0.16
            reasons.append(f"{st.mss} market-structure shift")
        if div:
            strength += 0.14
            reasons.append(f"{div} RSI divergence")
        if st.sweep:
            strength += 0.10
            reasons.append(f"{st.sweep} sweep")
        strength *= _regime_mult(state, self.tags)
        if strength < 0.45:
            return None
        return _build_signal(state, self.cfg, self.name, side, strength, reasons, stop_mult=1.5)


class OrderBlockStrategy(Strategy):
    name = "order_block"
    tags = {"smc", "structure", "support_resistance"}

    def evaluate(self, state):
        st = state.extra.get("structure")
        if st is None:
            return None
        price = state.price
        zones = list(getattr(st, "order_blocks", [])) + list(getattr(st, "fvgs", []))
        for zone in reversed(zones):
            if not zone.contains(price):
                continue
            side = "LONG" if zone.direction == "bullish" else "SHORT"
            if not _htf_allows(state, side, 0.25) or not _candle_confirms(state.primary, side):
                continue
            strength = 0.44 + (0.08 if zone.kind == "order_block" else 0.04)
            strength *= _regime_mult(state, self.tags)
            return _build_signal(
                state, self.cfg, self.name, side, strength,
                [f"price at {zone.direction} {zone.kind.replace('_', ' ')}",
                 f"zone {zone.bottom:.6g} - {zone.top:.6g}"],
                stop_mult=1.5,
            )
        return None


class VolumeSpike(Strategy):
    name = "volume_spike"
    tags = {"momentum", "breakout", "volatility"}

    def evaluate(self, state):
        s = _snap(state)
        er = s.get("er20")
        if er is not None and er < 0.14:
            return None
        ratio = s.get("volume_ratio")
        candles = state.primary
        if not candles or not ratio or ratio < 1.9:
            return None
        c = candles[-1]
        rng = max(1e-12, c.high - c.low)
        body = abs(c.close - c.open) / rng
        if body < 0.55:
            return None
        side = "LONG" if c.close > c.open else "SHORT"
        if not _htf_allows(state, side, 0.20):
            return None
        e21 = s.get("ema21")
        if e21 and ((side == "LONG" and c.close < e21) or (side == "SHORT" and c.close > e21)):
            return None
        rsi = s.get("rsi14")
        if rsi is not None and ((side == "LONG" and rsi > 74) or (side == "SHORT" and rsi < 26)):
            return None
        strength = 0.42 + min(0.25, (ratio - 1.5) * 0.12) + min(0.12, body * 0.15)
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"volume {ratio:.1f}x average", f"{side} body {body:.0%} of range"],
            stop_mult=1.5,
        )


class VolatilityExpansion(Strategy):
    name = "volatility_expansion"
    tags = {"volatility", "breakout"}

    def evaluate(self, state):
        ind = state.ind
        widths = [w for w in ind.get("bb_width", []) if w is not None]
        if len(widths) < 30:
            return None
        recent = widths[-1]
        baseline = sorted(widths[-60:-5])
        if not baseline:
            return None
        p25 = baseline[int(len(baseline) * 0.25)]
        candles = state.primary
        if len(candles) < 22:
            return None
        c = candles[-1]
        prev_high = max(x.high for x in candles[-21:-1])
        prev_low = min(x.low for x in candles[-21:-1])
        if recent > p25 * 1.15 and c.close > prev_high:
            side = "LONG"
        elif recent > p25 * 1.15 and c.close < prev_low:
            side = "SHORT"
        else:
            return None
        s = _snap(state)
        er = s.get("er20")
        if er is not None and er < 0.14:
            return None
        ratio = s.get("volume_ratio")
        if not _htf_allows(state, side, 0.20) or (ratio is not None and ratio < 1.15) or not _candle_confirms(candles, side):
            return None
        strength = 0.40 + min(0.20, (recent / max(p25, 1e-9) - 1.0) * 0.3)
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"Bollinger width expanding ({recent:.2f}% vs {p25:.2f}%)",
             f"{side} range expansion"],
            stop_mult=1.5,
        )


class SupportResistance(Strategy):
    name = "support_resistance"
    tags = {"support_resistance", "mean_reversion", "range"}

    def evaluate(self, state):
        st = state.extra.get("structure")
        s = _snap(state)
        price, atr = state.price, s.get("atr14") or 0.0
        adx = s.get("adx14") or 0.0
        if st is None or not price or not atr or adx >= 32:
            return None
        to_support = abs(price - st.support) / atr if st.support else 99
        to_resistance = abs(price - st.resistance) / atr if st.resistance else 99
        rsi = s.get("rsi14") or 50
        side = ""
        if to_support <= 0.6 and rsi <= 45:
            side = "LONG"
        elif to_resistance <= 0.6 and rsi >= 55:
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.25) or not _candle_confirms(state.primary, side):
            return None
        strength = 0.40 + max(0.0, 0.18 * (0.8 - min(to_support, to_resistance)))
        strength *= _regime_mult(state, self.tags)
        level = st.support if side == "LONG" else st.resistance
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"{side} reaction at {level:.6g}", f"RSI {rsi:.1f}"],
            stop_mult=1.5,
        )


class OrderBookImbalance(Strategy):
    name = "orderbook_imbalance"
    tags = {"orderbook", "momentum", "volatility"}

    def evaluate(self, state):
        ob = state.orderbook
        if ob is None:
            return None
        imbalance = ob.imbalance(15)
        spread = ob.spread_bps()
        depth = ob.depth_usdt(state.contract, levels=15)
        max_spread = float(self.cfg.get("market.max_spread_bps", 18))
        if spread > max_spread or abs(imbalance) < 0.35 or depth < 5000.0:
            return None
        fast = float(state.extra.get("fast_trend", 0.0))
        side = "LONG" if imbalance > 0 else "SHORT"
        if not _htf_allows(state, side, 0.20):
            return None
        if side == "LONG" and fast < -0.2:
            return None
        if side == "SHORT" and fast > 0.2:
            return None
        strength = 0.38 + min(0.25, (abs(imbalance) - 0.35) * 0.8)
        strength *= _regime_mult(state, self.tags)
        return _build_signal(
            state, self.cfg, self.name, side, strength,
            [f"order-book imbalance {imbalance:+.2f}", f"spread {spread:.1f}bps"],
            stop_mult=1.3, rr=max(1.0, float(self.cfg.get("strategy.take_profit_r", 1.7))),
        )


class SmartMoney(Strategy):
    name = "smc"
    tags = {"smc", "structure", "trend"}

    def evaluate(self, state):
        st = state.extra.get("structure")
        if st is None:
            return None
        side = ""
        reasons = []
        if st.mss == "bullish" or (st.bos == "bullish" and st.trend == "bullish"):
            side = "LONG"
        elif st.mss == "bearish" or (st.bos == "bearish" and st.trend == "bearish"):
            side = "SHORT"
        if not side or not _htf_allows(state, side, 0.25) or not _candle_confirms(state.primary, side):
            return None
        if side == "LONG" and st.zone_label == "premium":
            return None
        if side == "SHORT" and st.zone_label == "discount":
            return None
        strength = 0.44
        if st.mss:
            strength += 0.10
            reasons.append(f"{st.mss} MSS")
        if st.bos:
            strength += 0.08
            reasons.append(f"{st.bos} BOS")
        if st.fvgs:
            strength += 0.06
            reasons.append("unmitigated fair-value gap")
        if st.order_blocks:
            strength += 0.05
            reasons.append("order block nearby")
        strength *= _regime_mult(state, self.tags)
        return _build_signal(state, self.cfg, self.name, side, strength, reasons, stop_mult=1.5)


# ---------------------------------------------------------------------------
# selector
# ---------------------------------------------------------------------------
STRATEGIES = [
    TrendPullback, MomentumBreakout, BreakoutRetest, MeanReversion,
    LiquiditySweep, Reversal, OrderBlockStrategy, VolumeSpike,
    VolatilityExpansion, SupportResistance, OrderBookImbalance, SmartMoney,
]


@dataclass
class Selection:
    signal: Optional[StrategySignal] = None
    score: float = 0.0
    side: str = "NONE"
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    candidates: list[StrategySignal] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "score": round(self.score, 4),
            "signal": self.signal.to_dict() if self.signal else None,
            "candidates": [c.to_dict() for c in self.candidates[:5]],
            "reasons": self.reasons[:8],
            "warnings": self.warnings[:6],
        }


class StrategySelector:
    def __init__(self, config):
        self.cfg = config
        self.strategies = [cls(config) for cls in STRATEGIES]
        self.disabled_strategy_sides = {
            str(value).strip().upper()
            for value in config.get("strategy.disabled_strategy_sides", [])
            if str(value).strip()
        }
        self.min_reward_risk = float(config.get("strategy.min_reward_risk", 1.7))
        self.allow_long = bool(config.get("strategy.allow_long", True))
        self.allow_short = bool(config.get("strategy.allow_short", True))

    def select(self, state: MarketState, ensemble: Ensemble | None = None) -> Selection:
        candidates: list[StrategySignal] = []
        warnings: list[str] = []
        for strategy in self.strategies:
            try:
                signal = strategy.evaluate(state)
            except Exception as exc:
                warnings.append(f"{strategy.name}: {exc}")
                continue
            if signal is None or signal.score < 0.35:
                continue
            setup_key = f"{signal.strategy}:{signal.side}".upper()
            if setup_key in self.disabled_strategy_sides:
                warnings.append(f"{setup_key} disabled pending better trade evidence")
                continue
            if signal.side == "LONG" and not self.allow_long:
                continue
            if signal.side == "SHORT" and not self.allow_short:
                continue
            if signal.reward_risk < self.min_reward_risk:
                continue
            candidates.append(signal)

        if not candidates:
            return Selection(warnings=warnings or ["no strategy produced a valid signal"])

        candidates.sort(key=lambda s: s.score, reverse=True)
        best = candidates[0]
        side = best.side
        same_side = [c for c in candidates if c.side == side]
        opp_side = [c for c in candidates if c.side != side]

        confluence = min(0.10, 0.05 * max(0, len(same_side) - 1))
        if len(same_side) >= 2:
            best.reasons = (best.reasons + [f"{len(same_side)} strategies align {side}"])[:8]

        if opp_side and opp_side[0].score >= best.score * 0.85:
            conflict_penalty = float(self.cfg.get("strategy.conflict_penalty", 0.12))
            best = StrategySignal(
                strategy=best.strategy, side=best.side,
                score=clamp(best.score - conflict_penalty, 0.0, 1.0),
                confidence=clamp(best.confidence - conflict_penalty * 0.5, 0.0, 1.0),
                stop_pct=best.stop_pct, reward_risk=best.reward_risk,
                reasons=best.reasons, ts=best.ts,
            )
            warnings.append(f"competing {opp_side[0].strategy} {opp_side[0].side} signal")

        final = clamp(best.score + confluence, 0.0, 1.0)
        if ensemble is not None:
            if ensemble.side != "NONE" and ensemble.side != side:
                if (ensemble.confidence >= 0.56 and ensemble.score >= 0.16) or abs(ensemble.bias) >= 0.30:
                    warnings.append(f"strategy conflicts with ensemble ({ensemble.side})")
                    return Selection(
                        warnings=warnings + ["ensemble vetoed the opposing strategy"],
                        candidates=candidates,
                    )
                penalty = 0.20 if ensemble.confidence >= 0.52 else 0.12
                best = StrategySignal(
                    strategy=best.strategy, side=best.side,
                    score=clamp(best.score - penalty, 0.0, 1.0),
                    confidence=clamp(best.confidence - penalty, 0.0, 1.0),
                    stop_pct=best.stop_pct, reward_risk=best.reward_risk,
                    reasons=best.reasons + [f"ensemble favours {ensemble.side}"],
                    ts=best.ts,
                )
                warnings.append(f"strategy conflicts with ensemble ({ensemble.side})")
                final = clamp(best.score - 0.35 * ensemble.score, 0.0, 1.0)
            elif ensemble.side == side:
                best = StrategySignal(
                    strategy=best.strategy, side=best.side,
                    score=clamp(best.score + 0.10 * ensemble.score + confluence, 0.0, 1.0),
                    confidence=clamp(best.confidence + 0.10 * ensemble.confidence, 0.0, 0.95),
                    stop_pct=best.stop_pct, reward_risk=best.reward_risk,
                    reasons=best.reasons + ensemble.reasons[:2],
                    ts=best.ts,
                )
                final = clamp(0.60 * best.score + 0.40 * ensemble.score + confluence, 0.0, 1.0)
            else:
                final = clamp(0.75 * best.score + confluence, 0.0, 1.0)

        return Selection(
            signal=best,
            score=final,
            side=side,
            reasons=best.reasons[:6],
            warnings=warnings,
            candidates=candidates[:6],
        )


def _prev(series: Sequence[Any] | None) -> Any:
    if not series or len(series) < 2:
        return None
    return series[-2]


__all__ = [
    "Strategy", "StrategySelector", "Selection", "STRATEGIES",
    "TrendPullback", "MomentumBreakout", "BreakoutRetest", "MeanReversion",
    "LiquiditySweep", "Reversal", "OrderBlockStrategy", "VolumeSpike",
    "VolatilityExpansion", "SupportResistance", "OrderBookImbalance", "SmartMoney",
]
