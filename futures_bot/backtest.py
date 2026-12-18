"""Event-driven backtester for the futures strategies.

It uses the *same* agents, strategies, risk manager, trade manager and
portfolio accounting as the live engine.  Differences are explicit:

* historical candles replace live snapshots (no order book, no historical
  news headlines, so those agents contribute little);
* funding is applied from MEXC funding history at settlement timestamps;
* stops and targets are checked against each bar's high/low, with the stop
  assumed to trigger first when both are touched (conservative);
* entries fill at the bar close with adverse slippage and taker fees.
"""
from __future__ import annotations

import copy
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .agents.central import CentralDecisionEngine
from .analysis import indicators, patterns, regime as regime_mod
from .analysis.structure import analyze as analyze_structure
from .config import Config
from .exchange.client import MexcFuturesClient, MexcFuturesError
from .exchange.market import MarketData
from .execution import BacktestBroker
from .models import (
    Candle, Contract, FundingInfo, MacroView, MarketState, NewsView, Position,
    Ticker, now_ms,
)
from .models import Decision
from .portfolio import Portfolio
from .risk import RiskManager
from .strategies import StrategySelector
from .trade_manager import TradeManager
from .util import interval_seconds

log = logging.getLogger("futures.backtest")


@dataclass
class BacktestResult:
    symbol: str
    bars: int = 0
    starting_balance: float = 0.0
    ending_equity: float = 0.0
    net_pnl: float = 0.0
    return_pct: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    max_drawdown_pct: float = 0.0
    trades: int = 0
    fees: float = 0.0
    funding: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    expectancy: float = 0.0
    equity_curve: list[dict[str, float]] = field(default_factory=list)
    trade_log: list[dict[str, Any]] = field(default_factory=list)
    strategy_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    side_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    strategy_side_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    skipped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol, "bars": self.bars,
            "starting_balance": round(self.starting_balance, 6),
            "ending_equity": round(self.ending_equity, 6),
            "net_pnl": round(self.net_pnl, 6),
            "return_pct": round(self.return_pct, 3),
            "win_rate": round(self.win_rate, 2),
            "profit_factor": round(self.profit_factor, 3),
            "max_drawdown_pct": round(self.max_drawdown_pct, 3),
            "trades": self.trades, "fees": round(self.fees, 6),
            "funding": round(self.funding, 6),
            "avg_win": round(self.avg_win, 6), "avg_loss": round(self.avg_loss, 6),
            "expectancy": round(self.expectancy, 6),
            "strategy_stats": self.strategy_stats,
            "side_stats": self.side_stats,
            "strategy_side_stats": self.strategy_side_stats,
            "skipped_reason": self.skipped_reason,
            "equity_curve": self.equity_curve[-200:],
            "trade_log": self.trade_log[-50:],
        }


class Backtester:
    def __init__(self, config, client: MexcFuturesClient | None = None):
        self.cfg = config
        self.client = client or MexcFuturesClient(
            base_url=str(config.get("exchange.base_url", "https://contract.mexc.com")),
            timeout=int(config.get("exchange.timeout", 15)),
        )
        self.market = MarketData(self.client, config)
        self.interval = str(config.get("market.primary_interval", "Min5"))
        self.interval_seconds = interval_seconds(self.interval)
        self.htf_seconds = interval_seconds(str(config.get("market.htf_interval", "Min15")))
        self.group = max(1, int(self.htf_seconds / self.interval_seconds))
        self.min_history = int(config.get("strategy.min_history_bars", 120))

    # ------------------------------------------------------------------ api
    def run(
        self,
        symbols: Sequence[str],
        days: int = 30,
        balance: float = 1.0,
        interval: str | None = None,
        max_bars: int = 8000,
        verbose: bool = False,
    ) -> dict[str, Any]:
        if interval:
            self.interval = interval
            self.interval_seconds = interval_seconds(interval)
            self.group = max(1, int(self.htf_seconds / self.interval_seconds))
        results: list[BacktestResult] = []
        for symbol in symbols:
            symbol = symbol.upper()
            log.info("backtesting %s", symbol)
            try:
                result = self.run_symbol(symbol, days, balance, max_bars=max_bars)
            except Exception as exc:
                log.exception("backtest failed for %s: %s", symbol, exc)
                result = BacktestResult(symbol=symbol, skipped_reason=str(exc))
            results.append(result)
            if verbose:
                log.info(
                    "%s: %+.4f USDT (%+.2f%%), %d trades, PF %.2f, DD %.1f%%",
                    symbol, result.net_pnl, result.return_pct, result.trades,
                    result.profit_factor, result.max_drawdown_pct,
                )
        return self._aggregate_results(results)

    def walk_forward(
        self,
        symbols: Sequence[str],
        days: int = 60,
        balance: float = 1.0,
        splits: int = 3,
        interval: str | None = None,
        max_bars: int = 12000,
    ) -> dict[str, Any]:
        """Evaluate sequential out-of-sample folds with the same parameters."""
        if interval:
            self.interval = interval
            self.interval_seconds = interval_seconds(interval)
            self.group = max(1, int(self.htf_seconds / self.interval_seconds))
        folds: list[dict[str, Any]] = []
        for symbol in symbols:
            symbol = symbol.upper()
            contract = self.market.contract(symbol)
            if contract is None:
                folds.append({"symbol": symbol, "error": "unknown contract"})
                continue
            candles = self._closed_candles(self.market.history(symbol, self.interval, days))
            if len(candles) < self.min_history * 2:
                folds.append({"symbol": symbol, "error": "not enough history"})
                continue
            candles = candles[-max_bars:]
            size = len(candles) // (splits + 1)
            if size < self.min_history:
                folds.append({"symbol": symbol, "error": "folds too small"})
                continue
            funding = self._funding_map(symbol)
            for k in range(1, splits + 1):
                segment = candles[k * size: (k + 1) * size]
                result = self._simulate(symbol, segment, balance, funding)
                folds.append({
                    "symbol": symbol, "fold": k, "bars": result.bars,
                    "net_pnl": round(result.net_pnl, 6),
                    "return_pct": round(result.return_pct, 3),
                    "trades": result.trades,
                    "profit_factor": round(result.profit_factor, 3),
                    "max_drawdown_pct": round(result.max_drawdown_pct, 3),
                })
        usable = [f for f in folds if "net_pnl" in f and f.get("trades", 0) > 0]
        degradation = None
        if len(usable) >= 2:
            first = usable[0]["profit_factor"]
            last = usable[-1]["profit_factor"]
            degradation = round(last - first, 3)
        return {"folds": folds, "profit_factor_degradation": degradation}

    def sensitivity(
        self,
        symbol: str,
        days: int = 30,
        balance: float = 1.0,
        entry_scores: Sequence[float] = (0.50, 0.55, 0.60, 0.65),
        interval: str | None = None,
    ) -> list[dict[str, Any]]:
        """Coarse parameter sensitivity, not a substitute for walk-forward."""
        if interval:
            self.interval = interval
            self.interval_seconds = interval_seconds(interval)
            self.group = max(1, int(self.htf_seconds / self.interval_seconds))
        contract = self.market.contract(symbol.upper())
        if contract is None:
            return [{"error": "unknown contract"}]
        candles = self._closed_candles(self.market.history(symbol.upper(), self.interval, days))
        funding = self._funding_map(symbol.upper())
        out = []
        for score in entry_scores:
            cfg = self._with_overrides({"strategy.entry_score": float(score)})
            tester = Backtester(cfg, self.client)
            tester.interval = self.interval
            tester.interval_seconds = self.interval_seconds
            tester.group = self.group
            result = tester._simulate(symbol.upper(), candles, balance, funding)
            out.append({
                "entry_score": score, "net_pnl": round(result.net_pnl, 6),
                "trades": result.trades, "profit_factor": round(result.profit_factor, 3),
                "win_rate": round(result.win_rate, 2),
                "max_drawdown_pct": round(result.max_drawdown_pct, 3),
            })
        return out

    # ------------------------------------------------------------ one symbol
    def run_symbol(
        self, symbol: str, days: int, balance: float, max_bars: int = 8000,
    ) -> BacktestResult:
        contract = self.market.contract(symbol)
        if contract is None:
            return BacktestResult(symbol=symbol, skipped_reason="unknown contract")
        candles = self._closed_candles(self.market.history(symbol, self.interval, days))
        if len(candles) < self.min_history + 20:
            return BacktestResult(
                symbol=symbol, bars=len(candles),
                skipped_reason=f"only {len(candles)} candles (need {self.min_history + 20})",
            )
        candles = candles[-max_bars:]
        funding = self._funding_map(symbol)
        return self._simulate(symbol, candles, balance, funding)

    def _simulate(
        self, symbol: str, candles: list[Candle], balance: float,
        funding_map: dict[int, float] | None = None,
    ) -> BacktestResult:
        result = BacktestResult(symbol=symbol, bars=len(candles), starting_balance=balance)
        contract = self.market.contract(symbol)
        if contract is None:
            result.skipped_reason = "unknown contract"
            return result
        if len(candles) < self.min_history + 10:
            result.skipped_reason = "not enough candles"
            return result

        pf = Portfolio(starting_balance=balance, mode="backtest")
        broker = BacktestBroker(self.cfg)
        risk = RiskManager(self.cfg)
        manager = TradeManager(self.cfg)
        selector = StrategySelector(self.cfg)
        central = CentralDecisionEngine(self.cfg)
        entry_score = float(self.cfg.get("strategy.entry_score", 0.42))
        min_conf = float(self.cfg.get("strategy.min_agent_confidence", 0.52))
        allow_long = bool(self.cfg.get("strategy.allow_long", True))
        allow_short = bool(self.cfg.get("strategy.allow_short", True))

        ind_full = indicators.compute(candles)
        htf_candles = self._aggregate_candles(candles, self.group)
        htf_ind_full = indicators.compute(htf_candles) if len(htf_candles) > 5 else {}
        funding_map = funding_map or {}
        settlements = sorted(funding_map)

        start = max(self.min_history, 5)
        curve: list[dict[str, float]] = []
        prev_ts = candles[start - 1].ts if start > 0 else candles[0].ts
        htf_cache: dict[int, tuple[float, object | None]] = {}

        for i in range(start, len(candles)):
            candle = candles[i]
            ts = candle.ts
            pf.clock_ms = ts
            price = candle.close
            prices = {symbol: price}
            pf.roll_day(pf.equity(prices))

            # funding at settlement boundaries
            for settle in settlements:
                if prev_ts < settle <= ts:
                    self._apply_funding(pf, symbol, funding_map[settle])

            state = self._state(
                symbol, contract, candles, i, ind_full, htf_candles, htf_ind_full,
                funding_map, settlements, htf_cache=htf_cache,
            )
            prev_ts = ts
            if state is None:
                continue

            pos = pf.positions.get(symbol)
            if pos is not None:
                if self._intrabar_exit(pos, candle, ts, pf, broker, contract, symbol):
                    pass
                else:
                    decision = manager.manage(state, pos)
                    if decision.action == "EXIT":
                        self._close(pf, broker, contract, pos, price, ts,
                                    ", ".join(decision.reasons) or "exit")
                    elif decision.action == "MOVE_STOP":
                        stop = float(decision.meta.get("stop", 0) or 0)
                        if stop > 0:
                            pf.move_stop(symbol, stop)
                            if decision.meta.get("breakeven"):
                                pos.breakeven_done = True
                    elif decision.action == "MOVE_LEVELS":
                        stop = float(decision.meta.get("stop", 0) or 0)
                        target = float(decision.meta.get("take_profit", 0) or 0)
                        if stop > 0:
                            pf.move_stop(symbol, stop)
                        if target > 0:
                            pos.take_profit = target
                        if decision.meta.get("breakeven"):
                            pos.breakeven_done = True
                    elif decision.action in {"TRIM", "PARTIAL"}:
                        vol = contract.round_volume(pos.vol * float(decision.meta.get("pct", 0.5)), "down")
                        if vol >= contract.min_vol and (pos.vol - vol) >= contract.min_vol:
                            fill = broker.close_position(
                                symbol, pos.side, vol, price, contract, ts=ts,
                            )
                            pf.reduce_position(symbol, fill.vol, fill, "partial take")
                        else:
                            self._close(pf, broker, contract, pos, price, ts, "partial -> full")

            if symbol not in pf.positions:
                equity = pf.equity(prices)
                if (
                    allow_long or allow_short
                ) and (
                    risk.max_trades_day <= 0
                    or pf.trade_count_today() < risk.max_trades_day
                ):
                    ensemble = central.assess(state)
                    selection = selector.select(state, ensemble)
                    if (
                        selection.signal is not None and not ensemble.blocked
                        and selection.side in {"LONG", "SHORT"}
                        and selection.score >= entry_score
                        and ensemble.confidence >= min_conf
                    ):
                        htf_trend = float(state.extra.get("htf_trend", 0.0))
                        ok_htf = not (
                            (selection.side == "LONG" and htf_trend <= -0.35)
                            or (selection.side == "SHORT" and htf_trend >= 0.35)
                        )
                        if ok_htf and (selection.side == "LONG" and allow_long or selection.side == "SHORT" and allow_short):
                            sizing = risk.plan(
                                state, selection.side, equity, pf.available(prices),
                                selection.signal.stop_pct, selection.signal.reward_risk,
                            )
                            check = risk.can_enter(
                                state, selection.side, sizing, pf, prices,
                                strategy=selection.signal.strategy,
                            )
                            if sizing.ok and check.ok:
                                self._open(
                                    pf, broker, contract, state, selection, sizing, ts,
                                )

            if i % 12 == 0:
                eq = pf.equity(prices)
                curve.append({"ts": ts, "equity": round(eq, 6)})

        # liquidate at the end
        if symbol in pf.positions:
            pos = pf.positions[symbol]
            last = candles[-1]
            self._close(pf, broker, contract, pos, last.close, last.ts, "end of backtest")

        stats = pf.stats()
        result.ending_equity = pf.equity({symbol: candles[-1].close})
        result.net_pnl = result.ending_equity - balance
        result.return_pct = (result.net_pnl / balance * 100.0) if balance else 0.0
        result.win_rate = stats["win_rate"]
        result.profit_factor = stats["profit_factor"]
        result.trades = stats["trades"]
        result.fees = stats["fees"]
        result.funding = stats["funding"]
        result.avg_win = stats["avg_win"]
        result.avg_loss = stats["avg_loss"]
        result.expectancy = stats["expectancy"]
        result.max_drawdown_pct = self._max_drawdown(pf, curve)
        result.equity_curve = curve
        result.trade_log = [
            {
                "ts": t.closed_ts, "side": t.side, "strategy": t.strategy,
                "entry": round(t.entry_price, 8), "exit": round(t.exit_price, 8),
                "pnl": round(t.pnl, 6), "pnl_pct": round(t.pnl_pct, 2),
                "reason": t.reason,
            }
            for t in pf.trades[-50:]
        ]
        by_strategy: dict[str, dict[str, float]] = {}
        by_side: dict[str, dict[str, float]] = {}
        by_strategy_side: dict[str, dict[str, float]] = {}
        for trade in pf.trades:
            row = by_strategy.setdefault(
                trade.strategy or "unknown",
                {"trades": 0, "wins": 0, "net_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0},
            )
            row["trades"] += 1
            row["wins"] += 1 if trade.pnl > 0 else 0
            row["net_pnl"] += trade.pnl
            row["gross_win"] += max(0.0, trade.pnl)
            row["gross_loss"] += max(0.0, -trade.pnl)
            srow = by_side.setdefault(
                trade.side or "UNKNOWN",
                {"trades": 0, "wins": 0, "net_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0},
            )
            srow["trades"] += 1
            srow["wins"] += 1 if trade.pnl > 0 else 0
            srow["net_pnl"] += trade.pnl
            srow["gross_win"] += max(0.0, trade.pnl)
            srow["gross_loss"] += max(0.0, -trade.pnl)
            combo_key = f"{trade.strategy or 'unknown'}:{(trade.side or 'UNKNOWN').upper()}"
            crow = by_strategy_side.setdefault(
                combo_key, {"trades": 0, "wins": 0, "net_pnl": 0.0, "gross_win": 0.0, "gross_loss": 0.0},
            )
            crow["trades"] += 1
            crow["wins"] += 1 if trade.pnl > 0 else 0
            crow["net_pnl"] += trade.pnl
            crow["gross_win"] += max(0.0, trade.pnl)
            crow["gross_loss"] += max(0.0, -trade.pnl)
        result.strategy_stats = by_strategy
        result.side_stats = by_side
        result.strategy_side_stats = by_strategy_side
        return result

    # ------------------------------------------------------------- entries
    def _open(self, pf, broker, contract, state, selection, sizing, ts):
        fill = broker.open_position(
            state.symbol, selection.side, sizing.vol, state.price,
            contract, sizing.leverage, ts=ts,
        )
        stop_pct = sizing.stop_distance_pct
        rr = max(1.0, selection.signal.reward_risk)
        entry = fill.price
        raw_stop = entry * (1.0 - stop_pct / 100.0) if selection.side == "LONG" else entry * (1.0 + stop_pct / 100.0)
        raw_target = entry * (1.0 + stop_pct * rr / 100.0) if selection.side == "LONG" else entry * (1.0 - stop_pct * rr / 100.0)
        stop = contract.round_price(raw_stop, "down" if selection.side == "LONG" else "up")
        target = contract.round_price(raw_target, "up" if selection.side == "LONG" else "down")
        if selection.side == "LONG":
            if stop >= entry:
                stop = raw_stop
            if target <= entry:
                target = raw_target
        else:
            if stop <= entry:
                stop = raw_stop
            if target >= entry:
                target = raw_target
        margin = abs(fill.vol) * contract.contract_size * entry / max(1, sizing.leverage)
        pos = Position(
            symbol=state.symbol, side=selection.side, vol=fill.vol,
            entry_price=entry, leverage=sizing.leverage, margin=margin,
            stop=stop,
            take_profit=target,
            opened_ts=ts, initial_stop=stop,
            initial_vol=fill.vol, peak_price=entry, trough_price=entry,
            strategy=selection.signal.strategy, entry_score=selection.score,
            entry_reasons=selection.reasons[:6], mode="backtest",
            liquidation_price=contract.liquidation_price(selection.side, entry, sizing.leverage),
        )
        pos.set_contract_size(contract.contract_size)
        pos._atr = state.atr
        pf.open_position(pos, fill.fee)

    def _close(self, pf, broker, contract, pos, price, ts, reason):
        fill = broker.close_position(
            pos.symbol, pos.side, pos.vol, price, contract, ts=ts,
        )
        record = pf.reduce_position(pos.symbol, fill.vol, fill, reason)
        return record

    def _intrabar_exit(self, pos, candle, ts, pf, broker, contract, symbol) -> bool:
        price: Optional[float] = None
        reason = ""
        if pos.side == "LONG":
            if candle.low <= pos.stop:
                price = min(pos.stop, candle.open)
                reason = "breakeven/trailing stop" if (pos.breakeven_done and pos.stop >= pos.entry_price) else "stop"
            elif pos.take_profit > 0 and candle.high >= pos.take_profit:
                price = max(pos.take_profit, candle.open) if candle.open > pos.take_profit else pos.take_profit
                reason = "take profit"
        else:
            if candle.high >= pos.stop:
                price = max(pos.stop, candle.open)
                reason = "breakeven/trailing stop" if (pos.breakeven_done and pos.stop <= pos.entry_price) else "stop"
            elif pos.take_profit > 0 and candle.low <= pos.take_profit:
                price = min(pos.take_profit, candle.open) if candle.open < pos.take_profit else pos.take_profit
                reason = "take profit"
        if price is None:
            return False
        self._close(pf, broker, contract, pos, price, ts, reason)
        return True

    def _apply_funding(self, pf: Portfolio, symbol: str, rate: float) -> None:
        pos = pf.positions.get(symbol)
        if pos is None or rate == 0:
            return
        price = pos.entry_price
        notional = abs(pos.vol) * pos.entry_price * pos._contract_size
        pay = (pos.side == "LONG" and rate > 0) or (pos.side == "SHORT" and rate < 0)
        cost = notional * abs(rate)
        if pay:
            pf.balance -= cost
            pos.funding_paid += cost
        else:
            pf.balance += cost
            pos.funding_paid -= cost

    # ---------------------------------------------------------------- state
    def _state(
        self, symbol, contract, candles, i, ind_full, htf_candles,
        htf_ind_full, funding_map, settlements,
        htf_cache: dict[int, tuple[float, object | None]] | None = None,
    ) -> Optional[MarketState]:
        window = candles[max(0, i - 399): i + 1]
        if len(window) < self.min_history:
            return None
        lo = max(0, i + 1 - 150)
        ind = {k: v[lo: i + 1] for k, v in ind_full.items()}
        if not ind:
            return None
        st_win = window[-180:]
        st_lo = max(0, i + 1 - len(st_win))
        structure = analyze_structure(st_win, ind={"atr14": ind_full["atr14"][st_lo: i + 1]})
        pats = patterns.detect(window)
        pat_bias = patterns.bias(pats)

        htf_end = i // self.group
        if htf_cache is not None and htf_end in htf_cache:
            htf_trend, htf_structure = htf_cache[htf_end]
        else:
            htf_window = htf_candles[:htf_end][-200:]
            hwin_lo = max(0, htf_end - len(htf_window))
            htf_trend = 0.0
            htf_structure = None
            if len(htf_window) >= 60 and htf_ind_full:
                hlo = max(0, htf_end - 150)
                htf_ind = {k: v[hlo: htf_end] for k, v in htf_ind_full.items()}
                if htf_ind:
                    htf_trend = indicators.trend_score(htf_ind, htf_window) * 0.65
                    htf_structure = analyze_structure(
                        htf_window, ind={"atr14": htf_ind_full["atr14"][hwin_lo:htf_end]},
                    )
                    htf_trend += htf_structure.bias * 0.35
            else:
                htf_trend = indicators.trend_score(ind, window) * 0.6
            if htf_cache is not None:
                htf_cache[htf_end] = (htf_trend, htf_structure)

        fast_trend = indicators.momentum_score(ind)
        atr_pct = 0.0
        if ind.get("atr_pct") and ind["atr_pct"][-1] is not None:
            atr_pct = float(ind["atr_pct"][-1])
        price = candles[i].close
        lookback = max(1, int(86_400 / max(60, self.interval_seconds)))
        day_window = candles[max(0, i - lookback + 1): i + 1]
        amount24 = sum((c.amount or c.volume * c.close) for c in day_window)
        high24 = max(c.high for c in day_window)
        low24 = min(c.low for c in day_window)
        base_open = day_window[0].open if day_window else price
        rise = (price / base_open - 1.0) if base_open else 0.0
        spread = 2.0
        ticker = Ticker(
            symbol=symbol, last=price, bid=price * (1 - 0.0001),
            ask=price * (1 + 0.0001), volume24=0.0, amount24=amount24,
            hold_vol=0.0, high24=high24, low24=low24, rise_fall_rate=rise,
            funding_rate=0.0, index_price=price, fair_price=price, ts=candles[i].ts,
        )
        settle = [s for s in settlements if s <= candles[i].ts]
        rate = funding_map.get(settle[-1], 0.0) if settle else 0.0
        next_settle = next((s for s in settlements if s > candles[i].ts), candles[i].ts + 8 * 3_600_000)
        funding = FundingInfo(
            symbol=symbol, rate=rate, max_rate=0.0018, min_rate=-0.0018,
            collect_cycle=8, next_settle_time=next_settle,
            index_price=price, fair_price=price, ts=candles[i].ts,
        )
        news = NewsView(ts=candles[i].ts, macro_view=MacroView(fear_greed=50, ts=candles[i].ts))
        reg = regime_mod.detect(
            window, structure, spread_bps=spread, atr_pct=atr_pct,
            min_atr_pct=float(self.cfg.get("market.min_atr_pct", 0.12)),
            max_atr_pct=float(self.cfg.get("market.max_atr_pct", 9.0)),
            max_spread_bps=float(self.cfg.get("market.max_spread_bps", 18)),
            news_risk=0.0, fear_greed=50, ind=ind,
        )
        return MarketState(
            symbol=symbol, contract=contract, ticker=ticker,
            candles={self.interval: window},
            primary_interval=self.interval, ind=ind,
            regime=reg.label, regime_strength=reg.trend_strength,
            structure=structure.to_dict(), patterns=[p.name for p in pats],
            orderbook=None, funding=funding, oi_change_pct=0.0,
            news=news, ts=candles[i].ts, data_age_sec=0.0,
            extra={
                "structure": structure, "htf_structure": htf_structure,
                "htf_trend": max(-1.0, min(1.0, htf_trend)),
                "fast_trend": fast_trend,
                "pattern_bias": pat_bias,
                "pattern_names": [p.name for p in pats],
                "patterns": pats, "regime": reg, "regime_obj": reg,
                "ind_snapshot": indicators.snapshot(ind),
                "news_shock": False, "news_shock_reason": "",
                "quote": "USDT", "fear_greed": 50,
            },
        )

    # -------------------------------------------------------------- helpers
    def _funding_map(self, symbol: str) -> dict[int, float]:
        try:
            rows = self.client.funding_history(symbol, page=1, page_size=200)
        except MexcFuturesError:
            return {}
        out: dict[int, float] = {}
        for row in rows:
            ts = int(row.get("settleTime", 0) or 0)
            if ts > 0:
                out[ts] = float(row.get("fundingRate", 0) or 0)
        return out

    def _aggregate_results(self, results: list[BacktestResult]) -> dict[str, Any]:
        valid = [r for r in results if r.trades > 0 or not r.skipped_reason]
        total_start = sum(r.starting_balance for r in valid)
        total_end = sum(r.ending_equity for r in valid)
        trades = sum(r.trades for r in valid)
        gross_win = sum(r.avg_win * (r.win_rate / 100 * r.trades) for r in valid)
        gross_loss = sum(r.avg_loss * ((1 - r.win_rate / 100) * r.trades) for r in valid)
        wins = sum(r.win_rate / 100 * r.trades for r in valid)
        return {
            "symbols": [r.to_dict() for r in results],
            "summary": {
                "symbols": len(valid),
                "starting_balance": round(total_start, 6),
                "ending_equity": round(total_end, 6),
                "net_pnl": round(total_end - total_start, 6),
                "return_pct": round((total_end - total_start) / total_start * 100.0, 3) if total_start else 0.0,
                "trades": trades,
                "win_rate": round(wins / trades * 100.0, 2) if trades else 0.0,
                "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else round(gross_win, 3),
                "fees": round(sum(r.fees for r in valid), 6),
                "funding": round(sum(r.funding for r in valid), 6),
                "worst_drawdown_pct": round(max((r.max_drawdown_pct for r in valid), default=0.0), 3),
            },
        }

    @staticmethod
    def _aggregate_candles(candles: list[Candle], group: int) -> list[Candle]:
        if group <= 1:
            return list(candles)
        out: list[Candle] = []
        for i in range(0, len(candles), group):
            chunk = candles[i:i + group]
            if not chunk:
                continue
            out.append(Candle(
                ts=chunk[0].ts, open=chunk[0].open,
                high=max(c.high for c in chunk), low=min(c.low for c in chunk),
                close=chunk[-1].close, volume=sum(c.volume for c in chunk),
                amount=sum(c.amount for c in chunk),
            ))
        return out


    @staticmethod
    def _max_drawdown(pf: Portfolio, curve: list[dict[str, float]]) -> float:
        if not curve:
            return pf.drawdown_pct()
        peak = 0.0
        worst = 0.0
        for point in curve:
            eq = float(point.get("equity", 0.0))
            peak = max(peak, eq)
            if peak > 0:
                worst = max(worst, (peak - eq) / peak * 100.0)
        return worst

    def _with_overrides(self, overrides: dict[str, Any]) -> Config:
        data = copy.deepcopy(self.cfg.data)
        for key, value in overrides.items():
            parts = key.split(".")
            cur = data
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = value
        return Config(data, self.cfg.path)

    def _closed_candles(self, candles: Sequence[Candle]) -> list[Candle]:
        """Exclude the still-forming latest candle from historical simulation."""
        cutoff = now_ms()
        duration_ms = self.interval_seconds * 1000
        return [candle for candle in candles if candle.ts + duration_ms <= cutoff]


@dataclass
class BacktestGateResult:
    ok: bool
    reason: str
    trades: int = 0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    net_pnl: float = 0.0
    strategy_trades: int = 0
    strategy_win_rate: Optional[float] = None
    cached: bool = False


class BacktestGate:
    """Empirical pre-trade backtest validator.

    Simulates the candidate symbol over recent bars before live execution and
    blocks symbols/strategies/sides that failed to produce mostly profitable
    trades in recent historical backtesting.
    """

    def __init__(self, config):
        self.cfg = config
        self.enabled = bool(config.get("backtest_gate.enabled", True))
        self.bars = max(240, int(config.get("backtest_gate.bars", 1200)))
        self.cache_seconds = max(60.0, float(config.get("backtest_gate.cache_minutes", 20)) * 60.0)
        self.min_trades = max(1, int(config.get("backtest_gate.min_trades", 3)))
        self.min_win_rate = float(config.get("backtest_gate.min_win_rate", 60.0))
        self.min_profit_factor = float(config.get("backtest_gate.min_profit_factor", 1.40))
        self.dynamic_profit_factor = bool(config.get("backtest_gate.dynamic_profit_factor", True))
        self.min_dynamic_profit_factor = max(
            1.0, float(config.get("backtest_gate.min_dynamic_profit_factor", 1.10)),
        )
        self.pf_sample_target = max(
            1, int(config.get("backtest_gate.pf_sample_target_trades", 30)),
        )
        self.pf_sample_penalty = max(
            0.0, float(config.get("backtest_gate.pf_sample_penalty", 0.25)),
        )
        self.pf_quality_discount = max(
            0.0, float(config.get("backtest_gate.pf_quality_discount", 0.35)),
        )
        self.min_strategy_trades = max(1, int(config.get("backtest_gate.min_strategy_trades", 2)))
        self.min_strategy_win_rate = float(config.get("backtest_gate.min_strategy_win_rate", 60.0))
        self.min_side_trades = max(1, int(config.get("backtest_gate.min_side_trades", self.min_strategy_trades)))
        self.min_strategy_side_trades = max(1, int(config.get("backtest_gate.min_strategy_side_trades", self.min_strategy_trades)))
        self.min_strategy_side_win_rate = float(config.get(
            "backtest_gate.min_strategy_side_win_rate", self.min_strategy_win_rate,
        ))
        self.require_sample = bool(config.get("backtest_gate.require_sample", True))
        self.side_check = bool(config.get("backtest_gate.side_check", True))
        self.min_side_win_rate = float(config.get("backtest_gate.min_side_win_rate", 55.0))
        self._cache: dict[tuple[str, str], tuple[float, BacktestResult]] = {}

    def verify(
        self,
        state: MarketState,
        strategy: str,
        side: str,
        market: Any = None,
        equity: float = 100.0,
        candles: Sequence[Candle] | None = None,
        signal_score: float = 0.0,
        signal_confidence: float = 0.0,
    ) -> BacktestGateResult:
        if not self.enabled:
            return BacktestGateResult(True, "backtest gate disabled")

        symbol = state.symbol.upper()
        interval = str(state.primary_interval or self.cfg.get("market.primary_interval", "Min5"))
        key = (symbol, interval)
        now = time.time()
        cached_hit = False
        res: Optional[BacktestResult] = None

        cached = self._cache.get(key)
        if cached and (now - cached[0]) < self.cache_seconds:
            res = cached[1]
            cached_hit = True
        else:
            hist = list(candles) if candles is not None else []
            if not hist and market is not None and hasattr(market, "history"):
                try:
                    days = max(1, math.ceil(self.bars * interval_seconds(interval) / 86_400))
                    hist = list(market.history(symbol, interval, days=days) or [])
                except Exception as exc:
                    log.debug("backtest gate history fetch failed for %s: %s", symbol, exc)
            if not hist and market is not None and hasattr(market, "klines"):
                try:
                    hist = list(market.klines(symbol, interval, self.bars, refresh=False) or [])
                except Exception as exc:
                    log.debug("backtest gate kline fetch failed for %s: %s", symbol, exc)
            if len(hist) < len(state.primary):
                hist = list(state.primary)
            hist = [
                candle for candle in hist
                if candle.ts + interval_seconds(interval) * 1000 <= now_ms()
            ]

            min_history = int(self.cfg.get("strategy.min_history_bars", 120))
            if len(hist) < min_history + 20:
                if self.require_sample:
                    return BacktestGateResult(
                        False,
                        f"insufficient candle history ({len(hist)} bars) for backtest verification",
                    )
                return BacktestGateResult(True, "insufficient history skipped")

            tester = Backtester(self.cfg, getattr(market, "client", None))
            tester.interval = interval
            tester.interval_seconds = interval_seconds(interval)
            tester.group = max(1, int(tester.htf_seconds / max(1, tester.interval_seconds)))
            tester.market._contracts = {symbol: state.contract}
            tester.market._contracts_ts = now
            # Simulate with at least 100 USDT so contract min-notional doesn't mask signal accuracy.
            sim_balance = max(100.0, float(equity or 0.0))
            funding = tester._funding_map(symbol)
            res = tester._simulate(symbol, hist[-self.bars:], sim_balance, funding)
            self._cache[key] = (now, res)

        strat_row = (res.strategy_stats or {}).get(strategy or "")
        strat_trades = int(strat_row.get("trades", 0)) if strat_row else 0
        strat_wr = (
            (float(strat_row.get("wins", 0)) / strat_trades * 100.0)
            if strat_row and strat_trades > 0 else None
        )
        combo_key = f"{strategy or 'unknown'}:{side.upper()}"
        combo_row = (res.strategy_side_stats or {}).get(combo_key)
        combo_trades = int(combo_row.get("trades", 0)) if combo_row else 0
        required_profit_factor = self._required_profit_factor(
            combo_trades, signal_score, signal_confidence,
        )

        if res.trades < self.min_trades:
            if self.require_sample:
                return BacktestGateResult(
                    False,
                    f"only {res.trades} backtest trades in {res.bars} bars (need >= {self.min_trades})",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )
            return BacktestGateResult(
                True, f"thin sample ({res.trades} trades)", trades=res.trades,
                win_rate=res.win_rate, profit_factor=res.profit_factor,
                net_pnl=res.net_pnl, strategy_trades=strat_trades,
                strategy_win_rate=strat_wr, cached=cached_hit,
            )

        if res.win_rate < self.min_win_rate:
            return BacktestGateResult(
                False,
                f"symbol backtest win rate {res.win_rate:.1f}% < {self.min_win_rate:.0f}% ({res.trades} trades)",
                trades=res.trades, win_rate=res.win_rate,
                profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                cached=cached_hit,
            )

        if res.profit_factor < required_profit_factor:
            return BacktestGateResult(
                False,
                f"symbol backtest profit factor {res.profit_factor:.2f} < dynamic "
                f"requirement {required_profit_factor:.2f}",
                trades=res.trades, win_rate=res.win_rate,
                profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                cached=cached_hit,
            )

        if res.net_pnl <= 0:
            return BacktestGateResult(
                False,
                f"symbol backtest net PnL {res.net_pnl:+.4f} <= 0",
                trades=res.trades, win_rate=res.win_rate,
                profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                cached=cached_hit,
            )

        if strat_trades < self.min_strategy_trades:
            if self.require_sample:
                return BacktestGateResult(
                    False,
                    f"{strategy} has only {strat_trades} backtest trades (need >= {self.min_strategy_trades})",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )
        elif strat_row:
            if (strat_wr or 0.0) < self.min_strategy_win_rate or float(strat_row.get("net_pnl", 0.0)) <= 0:
                return BacktestGateResult(
                    False,
                    f"{strategy} won {int(strat_row.get('wins', 0))}/{strat_trades} "
                    f"({strat_wr:.0f}%) with PnL {float(strat_row.get('net_pnl', 0.0)):+.2f} on {symbol}",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )

        side_row = (res.side_stats or {}).get(side.upper())
        if self.side_check:
            st_trades = int(side_row.get("trades", 0)) if side_row else 0
            if st_trades < self.min_side_trades:
                if self.require_sample:
                    return BacktestGateResult(
                        False,
                        f"{side} has only {st_trades} backtest trades (need >= {self.min_side_trades})",
                        trades=res.trades, win_rate=res.win_rate,
                        profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                        strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                        cached=cached_hit,
                    )
            elif side_row:
                st_wr = float(side_row.get("wins", 0)) / st_trades * 100.0
                if st_wr < self.min_side_win_rate or float(side_row.get("net_pnl", 0.0)) <= 0:
                    return BacktestGateResult(
                        False,
                        f"{side} won {int(side_row.get('wins', 0))}/{st_trades} "
                        f"({st_wr:.0f}%) with PnL {float(side_row.get('net_pnl', 0.0)):+.2f} on {symbol}",
                        trades=res.trades, win_rate=res.win_rate,
                        profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                        strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                        cached=cached_hit,
                    )

        if combo_trades < self.min_strategy_side_trades:
            if self.require_sample:
                return BacktestGateResult(
                    False,
                    f"{strategy} {side} has only {combo_trades} backtest trades "
                    f"(need >= {self.min_strategy_side_trades})",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )
        elif combo_row:
            combo_wr = float(combo_row.get("wins", 0)) / combo_trades * 100.0
            if combo_wr < self.min_strategy_side_win_rate or float(combo_row.get("net_pnl", 0.0)) <= 0:
                return BacktestGateResult(
                    False,
                    f"{strategy} {side} won {int(combo_row.get('wins', 0))}/{combo_trades} "
                    f"({combo_wr:.0f}%) with PnL {float(combo_row.get('net_pnl', 0.0)):+.2f} on {symbol}",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )
            combo_gross_win = float(combo_row.get("gross_win", 0.0))
            combo_gross_loss = float(combo_row.get("gross_loss", 0.0))
            combo_pf = (
                combo_gross_win / combo_gross_loss
                if combo_gross_loss > 0
                else (999.0 if combo_gross_win > 0 else 0.0)
            )
            if combo_pf < required_profit_factor:
                return BacktestGateResult(
                    False,
                    f"{strategy} {side} backtest profit factor {combo_pf:.2f} < dynamic "
                    f"requirement {required_profit_factor:.2f} ({combo_trades} trades)",
                    trades=res.trades, win_rate=res.win_rate,
                    profit_factor=res.profit_factor, net_pnl=res.net_pnl,
                    strategy_trades=strat_trades, strategy_win_rate=strat_wr,
                    cached=cached_hit,
                )

        return BacktestGateResult(
            True,
            f"verified {res.trades} trades, win {res.win_rate:.1f}%, PF "
            f"{res.profit_factor:.2f} (dynamic minimum {required_profit_factor:.2f})",
            trades=res.trades, win_rate=res.win_rate,
            profit_factor=res.profit_factor, net_pnl=res.net_pnl,
            strategy_trades=strat_trades, strategy_win_rate=strat_wr,
            cached=cached_hit,
        )

    def _required_profit_factor(
        self, combo_trades: int, signal_score: float, signal_confidence: float,
    ) -> float:
        """Adapt the PF floor to sample reliability and setup quality.

        Low sample size raises the configured baseline. Stronger, higher-
        confidence setups can earn a limited discount, but the floor never
        drops below the configured positive-edge minimum.
        """
        if not self.dynamic_profit_factor:
            return self.min_profit_factor

        entry_score = float(self.cfg.get("strategy.entry_score", 0.42))
        min_confidence = float(self.cfg.get("strategy.min_agent_confidence", 0.52))
        score_target = max(entry_score + 0.05, float(self.cfg.get("backtest_gate.pf_score_target", 0.75)))
        confidence_target = max(
            min_confidence + 0.05,
            float(self.cfg.get("backtest_gate.pf_confidence_target", 0.80)),
        )
        score_quality = max(0.0, min(1.0, (signal_score - entry_score) / (score_target - entry_score)))
        confidence_quality = max(
            0.0,
            min(1.0, (signal_confidence - min_confidence) / (confidence_target - min_confidence)),
        )
        quality = 0.6 * score_quality + 0.4 * confidence_quality
        sample_quality = max(0.0, min(1.0, combo_trades / self.pf_sample_target))
        threshold = (
            self.min_profit_factor
            + self.pf_sample_penalty * (1.0 - sample_quality)
            - self.pf_quality_discount * quality
        )
        return max(self.min_dynamic_profit_factor, threshold)


__all__ = ["Backtester", "BacktestResult", "BacktestGate", "BacktestGateResult"]
