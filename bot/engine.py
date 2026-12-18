"""The 24/7 engine: one loop, executed forever.

Loop order matters.  Manage what you already own *before* looking for new
trades.  A trader who hunts for the next entry while a position is bleeding is
how accounts die.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from .analysis import build_context
from .broker import BrokerError, LiveBroker, PaperBroker, PositionGone
from .exchange.market import MarketData
from .exchange.mexc import MexcError, floor_to
from .journal import Journal
from .models import Decision, MarketContext, Position, now_ms
from .news import NewsEngine, NewsSnapshot
from .portfolio import Portfolio
from .risk import RiskManager
from .strategy import Ensemble, EnsembleResult
from .trade_manager import TradeManager
from .util import fmt_usd, human_age, utc_stamp

log = logging.getLogger("engine")


class Engine:
    def __init__(
        self,
        config,
        broker,
        market: MarketData,
        ensemble: Ensemble,
        risk: RiskManager,
        manager: TradeManager,
        news: NewsEngine,
        portfolio: Portfolio,
        journal: Journal,
        state_dir: str | Path = "state",
    ):
        self.cfg = config
        self.mode = str(config.get("mode", "paper"))
        self.broker = broker
        self.market = market
        self.ensemble = ensemble
        self.risk = risk
        self.manager = manager
        self.news_engine = news
        self.pf = portfolio
        self.journal = journal
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / f"portfolio_{self.mode}.json"

        self.interval = str(config.get("market.interval", "4h"))
        self.quote_asset = str(config.get("exchange.quote_asset", "USDT"))
        self.candle_limit = int(config.get("market.candle_limit", 300))
        self.loop_seconds = int(config.get("market.loop_seconds", 60))
        self.warmup = int(config.get("strategy.warmup_bars", 210))
        self.status_every = int(config.get("engine.status_every_loops", 1))
        self.auto_scan = bool(config.get("market.auto_scan", True))
        self.htf_factor = int(config.get("strategy.htf_factor", 8))
        self.scan_top_n = int(config.get("market.scan_top_n", 12))
        self.min_quote_vol = float(config.get("market.min_quote_volume_24h", 5_000_000))
        self.min_notional = float(config.get("risk.min_notional", 1.0))

        self._symbols: list[str] = [s.upper() for s in config.get("market.symbols", [])]
        self._last_bar_ts: dict[str, int] = {}
        self._loops = 0
        self._started = now_ms()
        self._news: NewsSnapshot = NewsSnapshot()
        self._last_news_refresh = 0.0
        self._prices: dict[str, float] = {}
        self._known_extra: set[str] = set()

    # --------------------------------------------------------------- startup
    def bootstrap(self) -> None:
        log.info("=" * 72)
        log.info("crypto bot starting | mode=%s | interval=%s | symbols=%d",
                 self.mode, self.interval, len(self._symbols))
        if isinstance(self.broker, PaperBroker):
            log.info("paper trading: simulated fills, real market data, no money at risk")
        else:
            log.info("LIVE TRADING: real orders will be sent to MEXC")
            self._reconcile_live()

        log.info("wallet: start=%s cash=%s", fmt_usd(self.pf.starting_balance), fmt_usd(self.pf.cash))
        log.info("risk: %s", self.risk.describe())

        if self.news_engine.enabled:
            self._news = self.news_engine.snapshot(force=True)
            log.info("news sentiment %+.2f (%s), %d headlines",
                     self._news.score, self._news.label, self._news.headline_count)

        if self._symbols:
            self._log_scan()

        if self.pf.positions:
            log.info("resuming with %d open position(s)", len(self.pf.positions))
            for pos in self.pf.positions.values():
                log.info("  %s qty=%.8f entry=%.6f stop=%.6f",
                         pos.symbol, pos.qty, pos.entry_price, pos.stop)
        log.info("=" * 72)

    def _log_scan(self) -> None:
        for symbol in self._symbols:
            try:
                candles = self.market.candles(symbol, self.interval, self.candle_limit)
                if len(candles) < self.warmup:
                    log.info("  %-10s only %d bars, needs %d", symbol, len(candles), self.warmup)
                    continue
                ctx = build_context(symbol, candles, self._news.score, self.htf_factor)
                result = self.ensemble.evaluate(ctx)
                log.info("  %-10s %-11s score=%+.2f  %s",
                         symbol, ctx.regime, result.score,
                         " | ".join(v.name for v in result.votes if abs(v.score) > 0.2))
            except Exception as exc:
                log.warning("  %-10s scan failed: %s", symbol, exc)

    # ------------------------------------------------------------------- run
    def run_forever(self, max_loops: int | None = None) -> None:
        self.bootstrap()
        try:
            while True:
                loop_start = time.monotonic()
                try:
                    self.step()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    log.exception("loop error: %s", exc)
                    self.journal.log_event(now_ms(), "ERROR", "loop", str(exc))

                self._loops += 1
                if max_loops is not None and self._loops >= max_loops:
                    log.info("reached max loops (%d), stopping", max_loops)
                    break

                elapsed = time.monotonic() - loop_start
                sleep_for = max(1.0, self.loop_seconds - elapsed)
                time.sleep(sleep_for)
        except KeyboardInterrupt:
            log.info("interrupted by user")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        try:
            self.pf.save(self.state_path)
            log.info("state saved to %s", self.state_path)
        except OSError as exc:
            log.error("could not save state: %s", exc)
        self.journal.close()
        log.info("engine stopped")

    # ------------------------------------------------------------------ step
    def step(self) -> None:
        ts = now_ms()
        self._reconcile_live()
        news = self._refresh_news()

        symbols = self._watchlist()
        contexts: dict[str, MarketContext] = {}
        results: dict[str, EnsembleResult] = {}
        prices: dict[str, float] = {}

        for symbol in symbols:
            try:
                candles = self.market.candles(symbol, self.interval, self.candle_limit)
                if len(candles) < self.warmup:
                    continue
                ctx = build_context(symbol, candles, news.score, self.htf_factor)
                contexts[symbol] = ctx
                prices[symbol] = ctx.price

                # count bars for open positions
                last_ts = self._last_bar_ts.get(symbol)
                if last_ts is not None and candles[-1].ts != last_ts:
                    pos = self.pf.positions.get(symbol)
                    if pos:
                        pos.bars_held += 1
                self._last_bar_ts[symbol] = candles[-1].ts

                book = None
                if symbol in self.pf.positions:
                    book = self.market.orderbook_imbalance(symbol, 10)
                results[symbol] = self.ensemble.evaluate(ctx, book_imbalance=book)
            except Exception as exc:
                log.debug("data error %s: %s", symbol, exc)

        # fall back to ticker prices for any position without a context
        for symbol in self.pf.positions:
            if symbol not in prices:
                try:
                    ticker = self.market.ticker(symbol)
                    prices[symbol] = float(ticker["lastPrice"])
                except Exception:
                    prices[symbol] = self.pf.positions[symbol].entry_price

        self._prices = prices

        if self.pf.roll_day(prices):
            pass

        # 1) manage what we already hold
        self._manage_positions(contexts, results, news, prices)

        # 2) look for new trades
        self._try_entries(contexts, results, prices, news)

        # 3) book keeping
        equity = self.pf.record_equity(prices, ts)
        self.journal.log_equity(ts, equity)
        if self._loops % max(1, self.status_every) == 0:
            self._print_status(prices, results, news, equity)
        if self._loops % 5 == 0:
            self.pf.save(self.state_path)

    # -------------------------------------------------------------- watchlist
    def _watchlist(self) -> list[str]:
        symbols = list(self._symbols)
        if self.auto_scan:
            try:
                extra = self.market.top_usdt_pairs(self.scan_top_n, self.min_quote_vol)
                for sym in extra:
                    if sym not in symbols:
                        symbols.append(sym)
            except Exception as exc:
                log.debug("auto scan failed: %s", exc)
        for sym in self.pf.positions:
            if sym not in symbols:
                symbols.append(sym)
        # keep it bounded so a single loop stays cheap
        return symbols[: max(self.scan_top_n, len(self._symbols)) + 5]

    # ------------------------------------------------------------------ news
    def _refresh_news(self) -> NewsSnapshot:
        if not self.news_engine.enabled:
            return NewsSnapshot()
        try:
            self._news = self.news_engine.snapshot()
        except Exception as exc:
            log.debug("news refresh failed: %s", exc)
        return self._news

    # ------------------------------------------------------------ management
    def _manage_positions(
        self,
        contexts: dict[str, MarketContext],
        results: dict[str, EnsembleResult],
        news: NewsSnapshot,
        prices: dict[str, float],
    ) -> None:
        for symbol, pos in list(self.pf.positions.items()):
            price = prices.get(symbol, pos.entry_price)
            ctx = contexts.get(symbol)

            if ctx is None:
                # No candle data (feed hiccup, delisted symbol).  Still honour
                # the hard stop so an open position is never left unguarded.
                if price > 0 and price <= pos.stop:
                    log.warning(
                        "%s: price %.6f hit stop %.6f without candle data - exiting",
                        symbol,
                        price,
                        pos.stop,
                    )
                    try:
                        self._execute_decision(
                            pos,
                            Decision(action="EXIT", reason="stop loss (price fallback)"),
                            price,
                        )
                    except PositionGone:
                        self._drop_gone(symbol)
                    except BrokerError as exc:
                        log.error("order rejected for %s: %s", symbol, exc)
                    except Exception as exc:
                        log.exception("failed to exit %s: %s", symbol, exc)
                else:
                    log.warning("%s: no candle data this loop, stop not evaluated", symbol)
                continue

            result = results.get(symbol)
            decision = self.manager.manage(ctx, pos, result, news)
            if decision.action == "HOLD":
                continue
            try:
                self._execute_decision(pos, decision, price)
            except PositionGone:
                self._drop_gone(symbol)
            except BrokerError as exc:
                log.error("order rejected for %s: %s", symbol, exc)
            except Exception as exc:
                log.exception("failed to manage %s: %s", symbol, exc)

    def _drop_gone(self, symbol: str) -> None:
        """The exchange holds none of this asset - stop tracking it."""
        pos = self.pf.positions.pop(symbol, None)
        if pos is not None:
            log.warning("%s: no balance on MEXC, removed from the local book", symbol)
            self.journal.log_event(
                now_ms(),
                "WARNING",
                "position_gone",
                f"{symbol}: no balance on exchange, removed locally",
            )

    def _execute_decision(self, pos: Position, decision: Decision, price: float) -> None:
        symbol = pos.symbol

        if decision.action == "MOVE_STOP":
            new_stop = float(decision.meta.get("stop", 0))
            if new_stop > 0:
                self.pf.move_stop(symbol, new_stop)
                if decision.meta.get("breakeven"):
                    pos.breakeven_done = True
                log.info("STOP  %s -> %.6f (%s)", symbol, new_stop, decision.reason)
                self.journal.log_event(now_ms(), "INFO", "move_stop", f"{symbol}: {decision.reason}")
            return

        if decision.action == "PARTIAL":
            pct = float(decision.meta.get("pct", 0.5))
            qty, close_all = self._partial_size(pos, price, pct)
            if qty <= 0:
                return
            fill = self.broker.market_sell(symbol, qty, price, close_all=close_all)
            close_remainder = close_all and self._is_dust(pos, fill.qty, price)
            record = self.pf.reduce_position(
                symbol, fill.qty, fill, decision.reason, close_remainder=close_remainder
            )
            pos.tp_hit += 1
            self._sync_cash()
            if record:
                self.journal.log_trade(record)
                self._log_result(record)
            return

        if decision.action == "EXIT":
            qty = pos.qty
            if qty <= 0:
                return
            fill = self.broker.market_sell(symbol, qty, price, close_all=True)
            close_remainder = self._is_dust(pos, fill.qty, price)
            record = self.pf.reduce_position(
                symbol, fill.qty, fill, decision.reason, close_remainder=close_remainder
            )
            self._sync_cash()
            if record:
                self.journal.log_trade(record)
                self._log_result(record)
            return

    def _log_result(self, record) -> None:
        log.info(
            "RESULT %s %+.6f (%+.2f%%) in %s via %s",
            record.symbol,
            record.pnl,
            record.pnl_pct,
            human_age(record.opened_ts),
            record.reason,
        )

    # ------------------------------------------------------------ live helpers
    def _sync_cash(self) -> None:
        """Live mode: the exchange is the source of truth for free cash."""
        if self.mode != "live" or not hasattr(self.broker, "free_quote"):
            return
        try:
            self.pf.cash = self.broker.free_quote()
        except Exception as exc:
            log.warning("could not sync cash from MEXC: %s", exc)

    def _partial_size(self, pos: Position, price: float, pct: float) -> tuple[float, bool]:
        """Return (quantity to sell, close the whole position?).

        On MEXC a partial exit must leave both sides above the exchange
        minimum.  If the position is too small to split, close it in one go
        rather than sending an order the exchange will reject.
        """
        qty = pos.qty * pct
        if self.mode != "live":
            remaining = (pos.qty - qty) * price
            if remaining < self.min_notional:
                return pos.qty, True
            return qty, False

        try:
            decimals = self.market.client.qty_decimals(pos.symbol)
            minimum = self.market.client.min_notional(pos.symbol, self.risk.min_notional)
        except Exception:
            decimals = self.risk.qty_decimals
            minimum = self.risk.min_notional

        sell_qty = floor_to(qty, decimals)
        remaining_qty = floor_to(pos.qty - sell_qty, decimals)
        if (
            sell_qty <= 0
            or sell_qty * price < minimum
            or remaining_qty <= 0
            or remaining_qty * price < minimum
        ):
            log.info(
                "%s: position too small to split (sell %.8f / keep %.8f, minimum %.2f %s) "
                "- closing the whole position",
                pos.symbol,
                sell_qty,
                remaining_qty,
                minimum,
                self.quote_asset,
            )
            return pos.qty, True
        return sell_qty, False

    def _is_dust(self, pos: Position, sold_qty: float, price: float) -> bool:
        """True when what is left after a full exit is below the exchange step."""
        left = pos.qty - sold_qty
        if left <= 0:
            return False
        if self.mode != "live":
            return left * price < self.min_notional
        try:
            minimum = self.market.client.min_notional(pos.symbol, self.risk.min_notional)
            step = 10 ** -self.market.client.qty_decimals(pos.symbol)
        except Exception:
            minimum = self.risk.min_notional
            step = 10 ** -self.risk.qty_decimals
        return left < step or left * price < minimum

    def _reconcile_live(self) -> None:
        """Match cash and position sizes to the exchange before doing anything."""
        if self.mode != "live" or not isinstance(self.broker, LiveBroker):
            return
        try:
            report = self.broker.reconcile(self.pf)
        except MexcError as exc:
            log.warning("live balance sync failed: %s", exc)
            return

        for symbol in report["removed"]:
            self.journal.log_event(
                now_ms(),
                "WARNING",
                "reconcile",
                f"{symbol}: no balance on exchange, removed locally",
            )
            self._last_bar_ts.pop(symbol, None)
        for symbol, (old, new) in report["adjusted"].items():
            self.journal.log_event(
                now_ms(),
                "WARNING",
                "reconcile",
                f"{symbol}: qty {old:.8f} -> {new:.8f} from exchange balance",
            )

        extra = report["extra"]
        new_assets = {a: q for a, q in extra.items() if a not in self._known_extra}
        described: list[str] = []
        for asset, qty in new_assets.items():
            try:
                value = qty * self.market.client.price(f"{asset}{self.quote_asset}")
            except Exception:
                value = None
            if value is not None and value < self.min_notional:
                continue  # dust, not worth reporting
            suffix = f" (~{fmt_usd(value)})" if value is not None else ""
            described.append(f"{qty:g} {asset}{suffix}")
        if described:
            message = "untracked MEXC balances (left untouched): " + ", ".join(described)
            log.warning("%s", message)
            self.journal.log_event(now_ms(), "WARNING", "reconcile", message)
        self._known_extra = set(extra)

    # ---------------------------------------------------------------- entries
    def _try_entries(
        self,
        contexts: dict[str, MarketContext],
        results: dict[str, EnsembleResult],
        prices: dict[str, float],
        news: NewsSnapshot,
    ) -> None:
        ok, why = self.risk.check_portfolio(self.pf, prices)
        if not ok:
            log.debug("entries blocked: %s", why)
            return

        candidates = [
            r
            for r in results.values()
            if r.score >= r.threshold
            and not r.blocked
            and r.symbol not in self.pf.positions
            and r.symbol in contexts
        ]
        if not candidates:
            return
        candidates.sort(key=lambda r: r.score, reverse=True)

        for result in candidates:
            if len(self.pf.positions) >= self.risk.max_positions:
                break
            ok, why = self.risk.check_portfolio(self.pf, prices)
            if not ok:
                break

            ctx = contexts[result.symbol]
            ok, why = self.risk.check_market(ctx, self.warmup)
            if not ok:
                log.debug("%s skipped: %s", result.symbol, why)
                continue

            atr = ctx.last("atr14")
            sizing = self.risk.size(self.pf, prices, result.symbol, ctx.price, atr)
            if not sizing.ok:
                log.info("SIZE  %s skipped: %s", result.symbol, sizing.reason)
                continue

            # live mode must also respect the exchange's own minimum
            if self.mode == "live":
                try:
                    exchange_min = self.market.client.min_notional(
                        result.symbol, self.risk.min_notional
                    )
                except Exception:
                    exchange_min = self.risk.min_notional
                if sizing.notional < exchange_min:
                    log.info(
                        "SIZE  %s skipped: %.4f below MEXC minimum %.4f "
                        "(fund the account or raise risk_per_trade_pct)",
                        result.symbol,
                        sizing.notional,
                        exchange_min,
                    )
                    continue

            self._open_position(result, ctx, sizing)

    def _open_position(self, result: EnsembleResult, ctx: MarketContext, sizing) -> None:
        symbol = result.symbol
        try:
            fill = self.broker.market_buy(symbol, sizing.notional, ctx.price)
        except BrokerError as exc:
            log.error("buy rejected for %s: %s", symbol, exc)
            return

        pos = self.risk.build_position(
            symbol=symbol,
            qty=fill.qty,
            entry_price=fill.price,
            stop_price=fill.price - sizing.stop_distance,
            entry_fee=fill.fee,
            score=result.score,
            reason=result.summary(),
            ts=fill.ts,
        )
        self.pf.add_position(pos, fill)
        self.journal.log_event(now_ms(), "INFO", "open", pos.entry_reason)

        log.info(
            "ENTRY %s %s @ %.6f size=%s stop=%.6f risk=%s score=%+.2f",
            symbol,
            "LONG",
            fill.price,
            fmt_usd(sizing.notional),
            pos.stop,
            fmt_usd(sizing.risk_amount),
            result.score,
        )
        log.info("      %s", result.summary())

    # ---------------------------------------------------------------- output
    def _print_status(
        self,
        prices: dict[str, float],
        results: dict[str, EnsembleResult],
        news: NewsSnapshot,
        equity: float,
    ) -> None:
        stats = self.pf.stats(prices)
        day_pct = self.pf.day_pnl_pct(prices)
        log.info(
            "--- %s | equity=%s (%+.2f%% day) | cash=%s | open=%d | trades=%d | win=%.0f%% | news=%+.2f %s",
            utc_stamp(),
            fmt_usd(equity),
            day_pct,
            fmt_usd(self.pf.cash),
            stats["open_positions"],
            stats["trades"],
            stats["win_rate"],
            news.score,
            news.label,
        )
        for symbol, pos in self.pf.positions.items():
            price = prices.get(symbol, pos.entry_price)
            r = pos.r_multiple(price)
            log.info(
                "    %-10s qty=%.8f entry=%.6f now=%.6f stop=%.6f  %+.2fR (%+.2f%%)",
                symbol,
                pos.qty,
                pos.entry_price,
                price,
                pos.stop,
                r,
                pos.unrealized_pct(price) * 100,
            )
        if not self.pf.positions and results:
            best = max(results.values(), key=lambda r: r.score)
            log.info(
                "    watching %d symbols, best: %s %s score=%+.2f",
                len(results),
                best.symbol,
                best.regime,
                best.score,
            )
