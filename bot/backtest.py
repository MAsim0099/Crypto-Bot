"""Event-driven backtester.

It reuses the *same* Portfolio, RiskManager, Ensemble and TradeManager classes
as the live engine.  That is deliberate: a backtest that runs different code
from production is a fairy tale.

Fills are conservative:
  * decisions are made on a closed bar and filled at the NEXT bar's open,
  * stop losses and take profits are checked against the bar's high/low,
  * stops are assumed to be hit before targets inside the same bar,
  * fees and slippage are charged on every fill.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .analysis import build_context
from .broker import PaperBroker
from .models import Candle, Decision, Position
from .portfolio import Portfolio
from .risk import RiskManager
from .strategy import Ensemble
from .trade_manager import TradeManager
from .util import fmt_pct, fmt_usd, utc_stamp

log = logging.getLogger("backtest")


@dataclass
class BacktestResult:
    symbol: str
    starting_balance: float
    ending_balance: float
    return_pct: float
    trades: int
    wins: int
    losses: int
    win_rate: float
    profit_factor: float
    max_drawdown_pct: float
    fees: float
    buy_and_hold_pct: float
    avg_bars_held: float
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    trade_log: list[dict[str, Any]] = field(default_factory=list)

    @property
    def edge_vs_hold(self) -> float:
        return self.return_pct - self.buy_and_hold_pct


class Backtester:
    def __init__(self, config):
        self.cfg = config
        self.ensemble = Ensemble(config)
        self.risk = RiskManager(config)
        self.manager = TradeManager(config, self.ensemble)
        self.warmup = int(config.get("strategy.warmup_bars", 210))
        self.candle_limit = int(config.get("market.candle_limit", 300))
        self.htf_factor = int(config.get("strategy.htf_factor", 8))
        self.fee_pct = float(config.get("backtest.fee_pct", 0.1))
        self.slippage_bps = float(config.get("backtest.slippage_bps", 5))

    # ------------------------------------------------------------------- run
    def run_symbol(
        self,
        symbol: str,
        candles: list[Candle],
        starting_balance: float = 100.0,
    ) -> BacktestResult:
        symbol = symbol.upper()
        if len(candles) < self.warmup + 20:
            raise ValueError(
                f"{symbol}: need at least {self.warmup + 20} bars, got {len(candles)}"
            )

        pf = Portfolio(starting_balance, self.fee_pct, mode="backtest")
        broker = PaperBroker(self.fee_pct, self.slippage_bps)
        pending: Decision | None = None
        pending_notional = 0.0
        holds: list[int] = []

        for i in range(self.warmup, len(candles)):
            bar = candles[i]
            prices = {symbol: bar.open}

            # ---- 1. execute last bar's decision at this bar's open ----------
            if pending is not None:
                if pending.action == "ENTER":
                    self._fill_entry(
                        pf, broker, symbol, pending_notional, bar.open, pending, bar.ts
                    )
                elif pending.action in ("EXIT", "PARTIAL") and symbol in pf.positions:
                    pos = pf.positions[symbol]
                    qty = pos.qty if pending.action == "EXIT" else pos.qty * float(
                        pending.meta.get("pct", 1.0)
                    )
                    if qty > 0:
                        fill = broker.market_sell(symbol, qty, bar.open, ts=bar.ts)
                        pf.reduce_position(symbol, qty, fill, pending.reason)
                        if pending.action == "PARTIAL":
                            pos.tp_hit += 1
                pending = None

            # ---- 2. intrabar stop / target checks (conservative order) -----
            if symbol in pf.positions:
                self._check_intrabar(pf, broker, symbol, bar)

            # ---- 3. mark to market and roll the day ------------------------
            prices = {symbol: bar.close}
            pf.roll_day(prices)

            # ---- 4. decide on the closed bar -------------------------------
            window = candles[max(0, i - self.candle_limit + 1) : i + 1]
            try:
                ctx = build_context(symbol, window, sentiment=0.0, htf_factor=self.htf_factor)
            except Exception as exc:
                log.debug("context failed at %d: %s", i, exc)
                pf.record_equity(prices, bar.ts)
                continue

            result = self.ensemble.evaluate(ctx)
            pos = pf.positions.get(symbol)

            if pos is not None:
                pos.bars_held += 1
                decision = self.manager.manage(ctx, pos, result)
                if decision.action in ("EXIT", "PARTIAL"):
                    pending = decision
                elif decision.action == "MOVE_STOP":
                    new_stop = float(decision.meta.get("stop", 0))
                    if new_stop > 0:
                        pf.move_stop(symbol, new_stop)
                        if decision.meta.get("breakeven"):
                            pos.breakeven_done = True
            elif pending is None:
                ok, _ = self.risk.check_portfolio(pf, prices, now=bar.ts)
                if ok and result.score >= result.threshold and not result.blocked:
                    market_ok, _ = self.risk.check_market(ctx, self.warmup)
                    if market_ok:
                        atr = ctx.last("atr14")
                        sizing = self.risk.size(pf, prices, symbol, ctx.price, atr)
                        if sizing.ok:
                            pending = Decision("ENTER", score=result.score, reason=result.summary())
                            pending_notional = sizing.notional
                            pending.meta = {
                                "stop_distance": sizing.stop_distance,
                                "score": result.score,
                                "reason": result.summary(),
                                "atr": atr,
                            }

            pf.record_equity(prices, bar.ts)

        # ---- close whatever is left at the final close ---------------------
        if symbol in pf.positions:
            last = candles[-1]
            pos = pf.positions[symbol]
            fill = broker.market_sell(symbol, pos.qty, last.close, ts=last.ts)
            pf.reduce_position(symbol, pos.qty, fill, "end of backtest")

        interval_ms = max(1, candles[1].ts - candles[0].ts) if len(candles) > 1 else 1
        for trade in pf.closed:
            holds.append(max(1, round((trade.closed_ts - trade.opened_ts) / interval_ms)))

        stats = pf.stats({symbol: candles[-1].close})
        first_close = candles[self.warmup].close
        last_close = candles[-1].close
        bh_pct = (last_close - first_close) / first_close * 100.0 if first_close else 0.0

        return BacktestResult(
            symbol=symbol,
            starting_balance=starting_balance,
            ending_balance=stats["equity"],
            return_pct=stats["return_pct"],
            trades=stats["trades"],
            wins=stats["wins"],
            losses=stats["losses"],
            win_rate=stats["win_rate"],
            profit_factor=stats["profit_factor"] if stats["profit_factor"] != float("inf") else 99.0,
            max_drawdown_pct=stats["max_drawdown_pct"],
            fees=stats["total_fees"],
            buy_and_hold_pct=bh_pct,
            avg_bars_held=(sum(holds) / len(holds)) if holds else 0.0,
            equity_curve=pf.equity_curve,
            trade_log=[t.to_dict() for t in pf.closed],
        )

    # ---------------------------------------------------------------- fills
    def _fill_entry(
        self,
        pf: Portfolio,
        broker: PaperBroker,
        symbol: str,
        notional: float,
        price: float,
        decision: Decision,
        ts: int,
    ) -> None:
        if notional <= 0 or price <= 0:
            return
        try:
            fill = broker.market_buy(symbol, notional, price, ts=ts)
        except Exception:
            return
        stop_distance = float(decision.meta.get("stop_distance", 0) or 0)
        if stop_distance <= 0:
            return
        pos = self.risk.build_position(
            symbol=symbol,
            qty=fill.qty,
            entry_price=fill.price,
            stop_price=fill.price - stop_distance,
            entry_fee=fill.fee,
            score=float(decision.meta.get("score", 0.0)),
            reason=str(decision.meta.get("reason", "")),
            ts=fill.ts,
        )
        pf.add_position(pos, fill)

    def _check_intrabar(
        self, pf: Portfolio, broker: PaperBroker, symbol: str, bar: Candle
    ) -> None:
        pos = pf.positions.get(symbol)
        if pos is None:
            return
        pos.peak_price = max(pos.peak_price, bar.high)
        pos.trough_price = min(pos.trough_price, bar.low)

        # stop first: assume the worst path through the bar
        if bar.low <= pos.stop:
            fill_price = min(bar.open, pos.stop) if bar.open < pos.stop else pos.stop
            fill = broker.market_sell(symbol, pos.qty, fill_price, ts=bar.ts)
            pf.reduce_position(symbol, pos.qty, fill, "stop loss")
            return

        # then the next take profit level
        while (
            symbol in pf.positions
            and pos.tp_hit < len(pos.take_profits)
            and bar.high >= pos.take_profits[pos.tp_hit]
        ):
            idx = pos.tp_hit
            target = pos.take_profits[idx]
            if idx < len(self.risk.partials):
                qty = pos.qty * self.risk.partials[idx]
                if qty * target < self.risk.min_notional:
                    qty = pos.qty
                fill = broker.market_sell(symbol, qty, target, ts=bar.ts)
                pf.reduce_position(symbol, qty, fill, f"take profit {idx+1}")
                pos.tp_hit += 1
                if symbol not in pf.positions:
                    return
            else:
                fill = broker.market_sell(symbol, pos.qty, target, ts=bar.ts)
                pf.reduce_position(symbol, pos.qty, fill, f"take profit {idx+1}")
                return

    # -------------------------------------------------------------- reporting
    def run_many(
        self,
        data: dict[str, list[Candle]],
        starting_balance: float = 100.0,
    ) -> list[BacktestResult]:
        results: list[BacktestResult] = []
        for symbol, candles in data.items():
            try:
                results.append(self.run_symbol(symbol, candles, starting_balance))
            except Exception as exc:
                log.error("%s backtest failed: %s", symbol, exc)
        return results


# ---------------------------------------------------------------------------
# pretty printing
# ---------------------------------------------------------------------------
def print_report(results: list[BacktestResult]) -> None:
    if not results:
        print("no results")
        return

    print()
    print("=" * 92)
    print(
        f"{'SYMBOL':<11}{'RETURN':>10}{'HOLD':>10}{'EDGE':>10}{'TRADES':>8}"
        f"{'WIN%':>7}{'PF':>7}{'MAXDD':>8}{'FEES':>10}"
    )
    print("-" * 92)
    for r in results:
        print(
            f"{r.symbol:<11}{fmt_pct(r.return_pct):>10}{fmt_pct(r.buy_and_hold_pct):>10}"
            f"{fmt_pct(r.edge_vs_hold):>10}{r.trades:>8}{r.win_rate:>6.0f}%"
            f"{r.profit_factor:>7.2f}{r.max_drawdown_pct:>7.1f}%{fmt_usd(r.fees):>10}"
        )
    print("-" * 92)

    total_start = sum(r.starting_balance for r in results)
    total_end = sum(r.ending_balance for r in results)
    total_trades = sum(r.trades for r in results)
    wins = sum(r.wins for r in results)
    print(
        f"{'TOTAL':<11}{fmt_pct((total_end-total_start)/total_start*100 if total_start else 0):>10}"
        f"{'':>10}{'':>10}{total_trades:>8}"
        f"{(wins/total_trades*100 if total_trades else 0):>6.0f}%"
        f"{'':>7}{'':>8}{fmt_usd(sum(r.fees for r in results)):>10}"
    )
    print("=" * 92)
    print(
        "Reminder: a backtest is a hypothesis test, not a promise. "
        "Fees, slippage and regime changes decide the real outcome."
    )


def sparkline(values: list[float], width: int = 60) -> str:
    if not values:
        return ""
    if len(values) > width:
        step = len(values) / width
        values = [values[int(i * step)] for i in range(width)]
    lo, hi = min(values), max(values)
    if hi == lo:
        return "-" * len(values)
    blocks = ".:-=+*#%@"
    out = []
    for v in values:
        idx = int((v - lo) / (hi - lo) * (len(blocks) - 1))
        out.append(blocks[idx])
    return "".join(out)


def print_detail(result: BacktestResult, limit: int = 15) -> None:
    print()
    print(f"--- {result.symbol} equity curve ---")
    print(sparkline([e for _, e in result.equity_curve]))
    print(f"start {fmt_usd(result.starting_balance)} -> end {fmt_usd(result.ending_balance)}")
    print()
    print(f"{'WHEN':<20}{'ENTRY':>12}{'EXIT':>12}{'PNL':>12}{'%':>8}  REASON")
    print("-" * 90)
    for t in result.trade_log[-limit:]:
        print(
            f"{utc_stamp(t['closed_ts']):<20}{t['entry_price']:>12.6f}{t['exit_price']:>12.6f}"
            f"{t['pnl']:>+12.6f}{t['pnl_pct']:>+7.2f}%  {t['reason'][:32]}"
        )
