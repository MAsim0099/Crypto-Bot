"""Autonomous futures engine.

Loop shape (every ``market.loop_seconds``):

1. read the durable control file (pause / kill switch);
2. refresh tickers and periodically reconcile with the exchange;
3. manage every open position (stop, target, trailing, time, regime, news);
4. scan the whole eligible universe and deeply analyse the shortlist;
5. let the agents and strategies propose a trade; risk has the final veto;
6. execute, confirm, persist, notify and publish dashboard state.

The engine never assumes a fill.  It only books a position after the broker
returns a confirmed fill with a positive filled volume.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from .agents.central import CentralDecisionEngine, Ensemble
from .analysis.context import ContextBuilder
from .backtest import BacktestGate
from .config import apply_overrides, override_path
from .control import ControlStore
from .database import Database
from .exchange.client import MexcFuturesClient, MexcFuturesError
from .exchange.market import MarketData
from .execution import BrokerError, LiveBroker, PositionGone
from .models import (
    Decision, Fill, NewsView, Position, TradeRecord, clamp, now_ms,
)
from .news import NewsEngine
from .notifications import Notifier
from .portfolio import Portfolio
from .risk import RiskManager
from .scanner import Scanner
from .strategies import Selection, StrategySelector
from .trade_manager import TradeManager
from .util import atomic_write_json, fmt_usd, human_age, utc_day, utc_stamp

log = logging.getLogger("futures.engine")


class EngineAlreadyRunning(RuntimeError):
    """A second live engine must never share the same state directory."""


def _acquire_engine_lock(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b" ")
                except OSError:
                    pass
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise EngineAlreadyRunning(
            f"another live engine is already running for {path}"
        ) from exc
    return fd


def _release_engine_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


class FuturesEngine:
    def __init__(self, config, broker: Any = None):
        self.cfg = config
        self.mode = "live"

        self.state_dir = Path(config.get("engine.state_dir", "futures_state"))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.portfolio_path = self.state_dir / "portfolio.json"
        self.state_path = self.state_dir / "live_state.json"
        self.control = ControlStore(config.get("engine.control_path", str(self.state_dir / "control.json")), "live")

        self.db = Database(config.get("engine.db_path", str(self.state_dir / "futures.db")))
        self.notifier = Notifier(config)

        api_key = os.environ.get("MEXC_API_KEY", "").strip()
        api_secret = os.environ.get("MEXC_API_SECRET", "").strip()
        self.client = MexcFuturesClient(
            api_key=api_key,
            api_secret=api_secret,
            base_url=str(config.get("exchange.base_url", "https://contract.mexc.com")),
            timeout=int(config.get("exchange.timeout", 15)),
            recv_window=int(config.get("exchange.recv_window", 5000)),
            rate_limit_per_sec=float(config.get("exchange.rate_limit_per_sec", 8)),
            max_retries=int(config.get("exchange.max_retries", 2)),
        )
        self.market = MarketData(self.client, config)
        if broker is not None:
            # test hook only: the live loop always constructs a LiveBroker
            self.broker = broker
        else:
            if not api_key or not api_secret:
                raise RuntimeError("live mode requires MEXC_API_KEY and MEXC_API_SECRET")
            if os.environ.get("LIVE_TRADING_CONFIRM", "").strip().upper() != "YES":
                raise RuntimeError("live mode requires LIVE_TRADING_CONFIRM=YES")
            self.broker = LiveBroker(self.client, self.market, config)

        self.news = NewsEngine(config)
        self.context = ContextBuilder(self.market, self.news, config)
        self.central = CentralDecisionEngine(config)
        # overrides.json is the dashboard's durable risk API; apply on boot too
        apply_overrides(config)
        self._overrides_text = self._read_overrides_text()
        self.selector = StrategySelector(config)
        self.risk = RiskManager(config)
        self.manager = TradeManager(config)
        self.scanner = Scanner(self.market, config)
        self.backtest_gate = BacktestGate(config)

        starting = float(config.get("engine.starting_balance", 1.0))
        self.pf = Portfolio.load(self.portfolio_path, starting_balance=starting, mode="live")
        if self.pf.mode != "live":
            log.warning("non-live portfolio state found - starting a clean live book")
            self.pf = Portfolio(starting_balance=0.0, mode="live")

        self.loop_seconds = max(1.0, float(config.get("market.loop_seconds", 3)))
        self.scan_every = max(5.0, float(config.get("market.scan_every_seconds", 45)))
        self.reconcile_every = max(3.0, float(config.get("engine.reconcile_seconds", 10)))
        self.equity_every = max(10.0, float(config.get("engine.equity_record_seconds", 60)))
        self.status_every = max(1, int(config.get("engine.status_every_loops", 20)))
        self.entry_score = float(config.get("strategy.entry_score", 0.42))
        self.min_agent_confidence = float(config.get("strategy.min_agent_confidence", 0.52))
        self.deep_n = int(config.get("market.deep_n", 24))

        self._prices: dict[str, float] = {}
        self._news_view = NewsView()
        self._latest_scan: list[dict[str, Any]] = []
        self._latest_decisions: list[dict[str, Any]] = []
        self._account: Any = None
        self._last_scan = 0.0
        self._last_reconcile = 0.0
        self._last_equity = 0.0
        self._last_flows = 0.0
        self._last_status = 0.0
        self._last_day = utc_day()
        self._last_curve = 0.0
        self._equity_curve: list[dict[str, Any]] = []
        self._loops = 0
        self._started_ts = 0
        self._stopping = False
        self._contract_count = 0

    # =================================================================== API
    def run(self, max_cycles: Optional[int] = None) -> None:
        lock_fd = _acquire_engine_lock(self.state_dir / "engine.lock")
        try:
            self._run(max_cycles)
        finally:
            _release_engine_lock(lock_fd)

    def _run(self, max_cycles: Optional[int] = None) -> None:
        self._started_ts = now_ms()
        log.info("=" * 72)
        log.info("MEXC USDT-M futures engine | mode=%s", self.mode.upper())
        log.info("wallet: %.4f USDT | state=%s", self.pf.balance, self.state_dir)
        self._check_live_startup()

        try:
            self._news_view = self.news.snapshot(force=True)
            self.news.macro(force=True)
            self._contract_count = len(self.market.eligible_contracts())
            self._reconcile(force=True)
            self._sync_day_baseline()
            self.db.event("INFO", "startup", f"engine started in {self.mode} mode")
            self.notifier.startup(self.mode, self.pf.equity(self._prices), self._contract_count)
            self._write_state()
            log.info("scanning %d eligible contracts", self._contract_count)
        except Exception as exc:
            log.exception("startup failed: %s", exc)
            self.notifier.error(f"startup failed: {exc}")
            raise

        try:
            while not self._stopping:
                control = self.control.load()
                if control.flatten_requested or control.kill_switch:
                    log.warning("flatten requested via control file")
                    self.flatten("kill switch")
                    control = self.control.update(flatten_requested=False)
                    if control.kill_switch:
                        break
                if not control.running:
                    log.warning("control file requested engine stop")
                    break
                if control.mode and control.mode != self.mode:
                    log.warning("control mode %s != engine mode %s", control.mode, self.mode)
                self._refresh_overrides()
                try:
                    self.cycle(paused=bool(control.paused))
                except MexcFuturesError as exc:
                    # transient DNS/network/rate-limit failures must not kill the bot
                    log.warning("market/network error, retrying: %s", exc)
                    try:
                        self.db.event("WARNING", "market", f"cycle skipped: {exc}")
                    except Exception:
                        pass
                    time.sleep(min(15.0, max(self.loop_seconds * 2, 5.0)))
                    continue
                if max_cycles is not None and self._loops >= int(max_cycles):
                    log.info("cycle limit reached (%d) - exiting", max_cycles)
                    break
                time.sleep(self.loop_seconds)
        except KeyboardInterrupt:
            log.warning("interrupted by user")
        except Exception as exc:
            log.exception("engine loop crashed: %s", exc)
            self.notifier.error(f"engine loop crashed: {exc}")
        finally:
            self._shutdown()

    def stop(self) -> None:
        self._stopping = True

    # ============================================================== overrides
    def _read_overrides_text(self) -> str:
        try:
            path = override_path(self.cfg)
            return path.read_text(encoding="utf-8") if path.exists() else ""
        except OSError:
            return ""

    def _refresh_overrides(self) -> None:
        """Apply dashboard-edited overrides.json on the next loop.

        RiskManager and StrategySelector snapshot config values at init, so a
        changed override file must rebuild them.  Credentials, leverage mode
        and strategy weights are deliberately not overridable.
        """
        text = self._read_overrides_text()
        if text == self._overrides_text:
            return
        self._overrides_text = text
        changed = apply_overrides(self.cfg)
        if not changed:
            return
        self.risk = RiskManager(self.cfg)
        self.selector = StrategySelector(self.cfg)
        self.backtest_gate = BacktestGate(self.cfg)
        self.entry_score = float(self.cfg.get("strategy.entry_score", 0.52))
        rendered = ", ".join(f"{k}={v}" for k, v in sorted(changed.items()))
        log.info("runtime risk overrides applied: %s", rendered)
        try:
            self.db.event("INFO", "overrides", f"runtime overrides applied: {rendered}")
        except Exception:
            pass

    def _sync_day_baseline(self) -> None:
        """Seed today's start equity from the live account, not stale state.

        The persisted balance can be out of date at startup (for example after
        a restart or after adopting exchange positions).  Using it as the
        daily-loss denominator makes the loss percentage meaningless.
        """
        day = utc_day()
        self.pf.roll_day(self.pf.equity(self._prices))
        realized = self.pf.realized_today()
        start = self.pf.balance + self.pf.net_withdrawals - realized
        if start <= 0:
            return
        entry = self.pf.daily.setdefault(
            day, {"pnl": 0.0, "trades": 0.0, "start_equity": start}
        )
        old = float(entry.get("start_equity", 0.0) or 0.0)
        if abs(old - start) > max(0.01, abs(start) * 0.005):
            entry["start_equity"] = start
            log.info(
                "day-start equity aligned with live account: %.4f -> %.4f USDT",
                old, start,
            )
            try:
                self.db.event(
                    "INFO", "startup",
                    f"day-start equity aligned with live account: {start:.4f} USDT",
                )
            except Exception:
                pass

    # ============================================================== startup
    def _check_live_startup(self) -> None:
        if os.environ.get("LIVE_TRADING_CONFIRM", "").strip().upper() != "YES":
            raise RuntimeError("LIVE_TRADING_CONFIRM=YES is required")
        snap = self.client.account_snapshot("USDT")
        equity = float(snap.get("equity", 0) or 0)
        if equity <= 0:
            raise RuntimeError("MEXC futures USDT account has zero equity")
        if not self.pf.positions and self.pf.starting_balance <= 0:
            self.pf.starting_balance = equity
            log.warning("live starting equity set to %.4f USDT", equity)
        if equity < 1.0:
            log.warning("equity %.4f USDT is below the typical 1 USDT minimum order", equity)

    # ================================================================ cycle
    def cycle(self, paused: bool = False) -> None:
        self._loops += 1
        tickers = self.market.tickers(refresh=True)
        self._prices = {s: t.last for s, t in tickers.items() if t.last > 0}
        self.pf.roll_day(self.pf.equity(self._prices))
        self._roll_day_if_needed()

        if now_ms() / 1000.0 - self._last_reconcile >= self.reconcile_every:
            self._reconcile()
            self._last_reconcile = now_ms() / 1000.0

        self._news_view = self.news.snapshot()
        self._manage_positions(self._news_view)

        if not paused:
            if now_ms() / 1000.0 - self._last_scan >= self.scan_every:
                self._scan_and_enter(self._news_view)
                self._last_scan = now_ms() / 1000.0
        else:
            log.debug("paused: managing exits only")

        if now_ms() / 1000.0 - self._last_equity >= self.equity_every:
            self.db.equity(self.pf, self._prices)
            self.db.daily(self.pf)
            self._last_equity = now_ms() / 1000.0

        self.pf.save(self.portfolio_path)
        self._write_state()

        if now_ms() / 1000.0 - self._last_status >= self.status_every * self.loop_seconds:
            self._last_status = now_ms() / 1000.0
            self._status_line()

    def _roll_day_if_needed(self) -> None:
        day = utc_day()
        if day != self._last_day:
            summary = self.pf.summary(self._prices)
            self.notifier.daily(summary)
            self.db.daily(self.pf)
            try:
                self.db.prune(30)
            except Exception as exc:
                log.debug("prune failed: %s", exc)
            self._last_day = day

    def _status_line(self) -> None:
        eq = self.pf.equity(self._prices)
        log.info(
            "status | equity %.4f | avail %.4f | positions %d | day PnL %+.4f | dd %.2f%% | %s",
            eq, self.pf.available(self._prices), len(self.pf.positions),
            self.pf.realized_today(), self.pf.drawdown_pct(eq),
            ",".join(sorted(self.pf.positions)) or "flat",
        )

    # ======================================================== reconciliation
    def _reconcile(self, force: bool = False) -> None:
        try:
            report = self.broker.reconcile(self.pf)
        except (BrokerError, MexcFuturesError) as exc:
            log.warning("live reconciliation failed: %s", exc)
            return
        self._account = report.get("account")
        self._sync_external_flows(force=force)
        for symbol in report.get("removed", []):
            pos = self.pf.positions.get(symbol)
            if pos is not None and self._book_external_close(pos):
                continue
            pos = self.pf.drop(symbol)
            if pos:
                log.warning(
                    "%s: local %s position no longer exists on MEXC - removed "
                    "(no closing fill found; check exchange history)",
                    symbol, pos.side,
                )
                self.db.event(
                    "WARNING", "reconcile",
                    f"{symbol}: position closed outside the bot; no closing fill found",
                )
        for symbol, (old, new) in (report.get("adjusted") or {}).items():
            log.warning("%s: position size reconciled %.8f -> %.8f", symbol, old, new)
            self.db.event("WARNING", "reconcile", f"{symbol}: size {old:.8f} -> {new:.8f}")
        for symbol in report.get("imported", []):
            pos = self.pf.positions.get(symbol)
            if pos:
                log.warning(
                    "%s: imported untracked exchange position %s %.8f at %.6g "
                    "(protective stop %.6g)",
                    symbol, pos.side, pos.vol, pos.entry_price, pos.stop,
                )
                self.db.event("WARNING", "reconcile", f"{symbol}: imported untracked position")
                self.notifier.risk(
                    f"Imported untracked position {pos.side} {symbol} {pos.vol:g} @ {pos.entry_price:.6g}"
                )
        extra = report.get("extra") or {}
        if extra:
            message = "untracked exchange balances (not touched): " + ", ".join(
                f"{qty:g} {asset}" for asset, qty in extra.items()
            )
            log.warning("%s", message)
            self.db.event("WARNING", "reconcile", message)
        for warning in report.get("warnings") or []:
            log.warning("reconcile: %s", warning)

    def _sync_external_flows(self, force: bool = False) -> None:
        """Keep withdrawals/deposits out of trading risk metrics.

        A withdrawal lowers exchange equity but is not a trading loss.  Without
        this adjustment the drawdown guard would treat it as one and lock
        entries permanently.
        """
        if not force and now_ms() / 1000.0 - self._last_flows < 300:
            return
        self._last_flows = now_ms() / 1000.0
        try:
            flows = float(self.broker.transfer_flows(self.pf.created_ts))
        except Exception as exc:
            log.debug("external flow sync failed: %s", exc)
            return
        if abs(flows - self.pf.net_withdrawals) < 1e-9:
            return
        log.info(
            "net external flows since book start: %+.4f -> %+.4f USDT",
            self.pf.net_withdrawals, flows,
        )
        self.pf.net_withdrawals = flows
        try:
            self.db.event(
                "INFO", "account", f"net external flows adjusted to {flows:+.4f} USDT"
            )
        except Exception:
            pass

    def _book_external_close(self, pos: Position) -> bool:
        """Book a close that happened outside the engine (manual / exchange).

        The position is already gone from the exchange, so the fill can only
        come from exchange order history.  Without this the local book silently
        loses the trade and its PnL.
        """
        try:
            known = self.db.order_oids(pos.symbol, pos.opened_ts)
        except Exception:
            known = set()
        try:
            orders = self.broker.external_close_orders(pos, known_oids=known)
        except Exception as exc:
            log.debug("%s: external close lookup failed: %s", pos.symbol, exc)
            return False
        if not orders:
            return False

        remaining = abs(pos.vol)
        booked = 0.0
        for row in orders:
            if remaining <= 1e-12:
                break
            deal = float(row.get("dealVol") or 0)
            price = float(row.get("dealAvgPrice") or row.get("price") or 0)
            if deal <= 0 or price <= 0:
                continue
            vol = min(remaining, deal)
            fee = (float(row.get("takerFee") or 0) + float(row.get("makerFee") or 0)) * (vol / deal)
            fill = Fill(
                symbol=pos.symbol,
                action=f"CLOSE_{pos.side}",
                vol=vol,
                price=price,
                fee=fee,
                ts=int(row.get("createTime") or now_ms()),
                order_id=str(row.get("orderId") or ""),
                external_oid=str(row.get("externalOid") or ""),
                deal_vol=vol,
                simulated=False,
                raw=row,
            )
            try:
                self.db.order(fill)
            except Exception:
                pass
            record = self.pf.reduce_position(
                pos.symbol, vol, fill,
                "closed outside the engine on MEXC (booked from exchange history)",
                close_remainder=(vol >= remaining - 1e-12),
            )
            remaining -= vol
            booked += vol
            if record:
                try:
                    self.db.trade(record)
                except Exception:
                    pass
                self.notifier.exit(record)
                log.info(
                    "RESULT %s %s %+.4f USDT (%+.1f%% margin) in %s via %s",
                    record.symbol, record.side, record.pnl, record.pnl_pct,
                    human_age(record.opened_ts), record.reason,
                )
        if booked <= 0:
            return False
        # reconcile already set balance from exchange equity, which includes
        # this close; re-sync so reduce_position does not double count it
        self._sync_live_account()
        self.db.event(
            "INFO", "reconcile",
            f"{pos.symbol}: booked external close {booked:g} from exchange history",
        )
        return True

    # ======================================================= position mgmt
    def _manage_positions(self, news_view: NewsView) -> None:
        for symbol, pos in list(self.pf.positions.items()):
            price = self._prices.get(symbol, pos.entry_price)
            try:
                state = self.context.build(symbol, news_view, deep=True)
            except Exception as exc:
                log.warning("%s: context build failed: %s", symbol, exc)
                state = None

            if state is None:
                self._price_only_guard(pos, price)
                continue

            try:
                decision = self.manager.manage(state, pos)
            except Exception as exc:
                log.warning("%s: management error: %s", symbol, exc)
                continue
            if decision.action == "HOLD":
                continue
            self._log_decision(decision)
            try:
                self._execute_decision(pos, decision, price)
            except PositionGone:
                self._position_gone(pos)
            except BrokerError as exc:
                log.error("%s: order rejected: %s", symbol, exc)
                self.db.event("ERROR", "order", f"{symbol}: {exc}")
                self.notifier.error(f"{symbol}: order rejected: {exc}")
            except Exception as exc:
                log.exception("%s: management failed: %s", symbol, exc)

    def _price_only_guard(self, pos: Position, price: float) -> None:
        """No candles available - still honour stop/target using the ticker."""
        if price <= 0:
            return
        hit = ""
        if pos.side == "LONG":
            if price <= pos.stop:
                hit = "stop (price fallback)"
            elif pos.take_profit > 0 and price >= pos.take_profit:
                hit = "take profit (price fallback)"
        else:
            if price >= pos.stop:
                hit = "stop (price fallback)"
            elif pos.take_profit > 0 and price <= pos.take_profit:
                hit = "take profit (price fallback)"
        if not hit:
            return
        log.warning("%s: %s at %.6g", pos.symbol, hit, price)
        self._log_decision(
            Decision(action="EXIT", symbol=pos.symbol, side=pos.side,
                     reasons=[hit], ts=now_ms())
        )
        try:
            self._close_position(pos, price, hit)
        except PositionGone:
            self._position_gone(pos)
        except BrokerError as exc:
            log.error("%s: fallback exit failed: %s", pos.symbol, exc)
            self.db.event("ERROR", "order", f"{pos.symbol}: fallback exit failed: {exc}")

    def _execute_decision(self, pos: Position, decision: Decision, price: float) -> None:
        if decision.action == "MOVE_STOP":
            stop = float(decision.meta.get("stop", 0) or 0)
            if stop > 0:
                self.pf.move_stop(pos.symbol, stop)
                if decision.meta.get("breakeven"):
                    pos.breakeven_done = True
                log.info("STOP %s -> %.6g (%s)", pos.symbol, stop, ", ".join(decision.reasons))
                self.db.event("INFO", "move_stop", f"{pos.symbol}: {stop:.6g} ({decision.reasons[0] if decision.reasons else ''})")
            return

        if decision.action == "MOVE_LEVELS":
            stop = float(decision.meta.get("stop", 0) or 0)
            target = float(decision.meta.get("take_profit", 0) or 0)
            if stop > 0:
                self.pf.move_stop(pos.symbol, stop)
            if target > 0:
                pos.take_profit = target
            if decision.meta.get("breakeven"):
                pos.breakeven_done = True
            log.info(
                "LEVELS %s -> stop %.6g target %.6g (%s)",
                pos.symbol, pos.stop, pos.take_profit, ", ".join(decision.reasons),
            )
            self.db.event(
                "INFO", "move_levels",
                f"{pos.symbol}: stop {pos.stop:.6g}, target {pos.take_profit:.6g}",
            )
            return

        if decision.action in {"TRIM", "PARTIAL"}:
            pct = float(decision.meta.get("pct", 0.5))
            vol = self._partial_volume(pos, price, pct)
            if vol <= 0:
                return
            if vol >= pos.vol * 0.999:
                self._close_position(pos, price, ", ".join(decision.reasons) or "partial")
            else:
                self._close_position(pos, price, ", ".join(decision.reasons) or "partial", vol=vol, partial=True)
            pos.tp_hit += 1
            return

        if decision.action == "EXIT":
            exit_price = float(decision.meta.get("exit_price", price) or price)
            self._close_position(pos, exit_price, ", ".join(decision.reasons) or "exit")

    def _partial_volume(self, pos: Position, price: float, pct: float) -> float:
        contract = self.market.contract(pos.symbol)
        if contract is None:
            return pos.vol
        want = contract.round_volume(pos.vol * clamp(pct, 0.01, 1.0), "down")
        remaining = contract.round_volume(pos.vol - want, "down")
        if want < contract.min_vol or remaining < contract.min_vol:
            return pos.vol
        return want

    def _close_position(
        self, pos: Position, price: float, reason: str,
        vol: float | None = None, partial: bool = False,
    ) -> Optional[TradeRecord]:
        contract = self.market.contract(pos.symbol)
        if contract is None:
            raise BrokerError(f"{pos.symbol}: contract metadata unavailable")
        qty = contract.round_volume(vol if vol is not None else pos.vol, "down")
        if qty <= 0:
            return None
        fill = self.broker.close_position(
            pos.symbol, pos.side, qty, price, contract, position_id=pos.position_id,
        )
        self.db.order(fill)
        record = self.pf.reduce_position(pos.symbol, fill.vol, fill, reason)
        if record:
            self.db.trade(record)
            self.db.decision(
                Decision(
                    action="EXIT", symbol=pos.symbol, side=pos.side,
                    reasons=[reason], confidence=1.0,
                    meta={"exit": record.exit_price, "pnl": record.pnl},
                    ts=now_ms(),
                ),
                self.mode,
            )
            log.info(
                "RESULT %s %s %+.4f USDT (%+.1f%% margin) in %s via %s",
                record.symbol, record.side, record.pnl, record.pnl_pct,
                human_age(record.opened_ts), record.reason,
            )
            self.notifier.exit(record)
        else:
            log.info(
                "%s: partial close %.8f @ %.6g (%s), %.8f left",
                pos.symbol, fill.vol, fill.price, reason, pos.vol,
            )
            self.db.event("INFO", "partial_exit", f"{pos.symbol}: {fill.vol:.8f} @ {fill.price:.6g}")
        self._sync_live_account()
        return record

    def _position_gone(self, pos: Position) -> None:
        self.pf.drop(pos.symbol)
        log.warning(
            "%s: exchange reports no position - removed locally. No synthetic PnL "
            "is recorded; verify the fill in MEXC history.",
            pos.symbol,
        )
        self.db.event("WARNING", "position_gone", f"{pos.symbol}: no position on exchange")
        self.notifier.risk(
            f"{pos.symbol}: position no longer exists on MEXC. Check exchange history; local state removed."
        )

    # ============================================================== scanning
    def _scan_and_enter(self, news_view: NewsView) -> None:
        try:
            candidates = self.scanner.rank(self.market.tickers())
        except Exception as exc:
            log.warning("scan failed: %s", exc)
            return
        self._latest_scan = [c.to_dict() for c in candidates[:40]]
        try:
            self.db.scan(self._latest_scan)
        except Exception as exc:
            log.debug("scan persistence failed: %s", exc)

        decisions: list[dict[str, Any]] = []
        eligible_setups: list[tuple[float, Any, Ensemble, Selection]] = []
        for candidate in self.scanner.deep(candidates):
            if len(self.pf.positions) >= self.risk.max_positions:
                break
            if candidate.symbol in self.pf.positions:
                continue
            state = self.context.build(candidate.symbol, news_view, deep=True)
            if state is None:
                continue
            try:
                ensemble = self.central.assess(state)
                selection = self.selector.select(state, ensemble)
            except Exception as exc:
                log.warning("%s: analysis failed: %s", candidate.symbol, exc)
                continue

            summary = self._selection_summary(state, ensemble, selection)
            decisions.append(summary)

            if ensemble.blocked:
                continue
            if selection.signal is None or selection.side == "NONE":
                continue
            if selection.score < self.entry_score:
                continue
            if ensemble.confidence < self.min_agent_confidence:
                continue

            side = selection.side
            htf = float(state.extra.get("htf_trend", 0.0))
            if side == "LONG" and htf <= -0.35:
                continue
            if side == "SHORT" and htf >= 0.35:
                continue

            quality = selection.score * (0.65 + 0.35 * ensemble.confidence)
            eligible_setups.append((quality, state, ensemble, selection))

        eligible_setups.sort(key=lambda item: item[0], reverse=True)
        for _, state, ensemble, selection in eligible_setups:
            if len(self.pf.positions) >= self.risk.max_positions:
                break
            try:
                if self._open_from_selection(state, ensemble, selection, verify_backtest=True):
                    break
            except PositionGone:
                existing = self.pf.positions.get(state.symbol)
                if existing is not None:
                    self._position_gone(existing)
                else:
                    log.warning(
                        "%s: exchange reported no position while opening; nothing to reconcile",
                        state.symbol,
                    )
                    self.db.event("WARNING", "position_gone", f"{state.symbol}: gone during entry")
            except BrokerError as exc:
                log.error("%s: entry rejected: %s", state.symbol, exc)
                self.db.event("ERROR", "entry", f"{state.symbol}: {exc}")
                self.notifier.error(f"{state.symbol}: entry rejected: {exc}")
            except Exception as exc:
                log.exception("%s: entry failed: %s", state.symbol, exc)

        self._latest_decisions = decisions[-24:]
        for item in decisions[-12:]:
            self.db.decision(
                Decision(
                    action=item["action"], symbol=item["symbol"], side=item["side"],
                    strategy=item.get("strategy", ""), score=item["score"],
                    confidence=item["confidence"],
                    reasons=item["reasons"][:6], warnings=item["warnings"][:6],
                    meta={"ensemble": item["ensemble"], "selection": item["selection"]},
                    ts=item["ts"],
                ),
                self.mode,
            )

    def _selection_summary(
        self, state, ensemble: Ensemble, selection: Selection,
    ) -> dict[str, Any]:
        action = "HOLD"
        if selection.signal and not ensemble.blocked and selection.side != "NONE":
            if selection.score >= self.entry_score and ensemble.confidence >= self.min_agent_confidence:
                htf = float(state.extra.get("htf_trend", 0.0))
                blocked_htf = (
                    (selection.side == "LONG" and htf <= -0.35)
                    or (selection.side == "SHORT" and htf >= 0.35)
                )
                if not blocked_htf:
                    action = f"ENTER_{selection.side}"
        return {
            "ts": now_ms(),
            "symbol": state.symbol,
            "action": action,
            "side": selection.side if selection.side != "NONE" else ensemble.side,
            "strategy": selection.signal.strategy if selection.signal else "",
            "score": round(selection.score, 4),
            "confidence": round(ensemble.confidence, 4),
            "reasons": (selection.reasons or ensemble.reasons)[:8],
            "warnings": (selection.warnings + ensemble.warnings)[:8],
            "ensemble": ensemble.to_dict(),
            "selection": selection.to_dict(),
            "regime": state.regime,
        }

    def _open_from_selection(
        self, state, ensemble: Ensemble, selection: Selection,
        verify_backtest: bool = False,
    ) -> bool:
        signal = selection.signal
        if signal is None:
            return False
        side = signal.side
        prices = self._prices
        equity = self.pf.equity(prices)
        available = self.pf.available(prices)
        existing = sum(
            abs(p.vol) * p.entry_price * p._contract_size
            for p in self.pf.positions.values()
            if p.symbol == state.symbol
        )
        sizing = self.risk.plan(
            state, side, equity, available, signal.stop_pct,
            signal.reward_risk, existing_symbol_exposure=existing,
        )
        check = self.risk.can_enter(
            state, side, sizing, self.pf, prices, strategy=signal.strategy,
        )
        if not sizing.ok or not check.ok:
            reason = sizing.reason if not sizing.ok else check.reason
            log.info("%s: %s setup rejected by risk: %s", state.symbol, side, reason)
            self.db.event("INFO", "risk_veto", f"{state.symbol}: {reason}")
            return False

        if verify_backtest:
            gate = self.backtest_gate.verify(
                state, signal.strategy, side, self.market, equity,
                signal_score=selection.score,
                signal_confidence=ensemble.confidence,
            )
            if not gate.ok:
                log.info(
                    "%s: %s %s rejected by backtest gate: %s",
                    state.symbol, side, signal.strategy, gate.reason,
                )
                self.db.event("INFO", "backtest_veto", f"{state.symbol}: {gate.reason}")
                return False
            log.info(
                "%s: %s %s %s",
                state.symbol, side, signal.strategy, gate.reason,
            )

        fill = self.broker.open_position(
            state.symbol, side, sizing.vol, state.price,
            state.contract, sizing.leverage,
            stop_price=sizing.stop_price, take_profit=sizing.take_profit,
        )
        self.db.order(fill)
        if fill.vol <= 0:
            raise BrokerError(f"{state.symbol}: zero filled volume")

        actual_vol = fill.vol
        stop_pct = sizing.stop_distance_pct or signal.stop_pct
        rr = max(1.0, signal.reward_risk)
        entry = fill.price
        raw_stop = entry * (1.0 - stop_pct / 100.0) if side == "LONG" else entry * (1.0 + stop_pct / 100.0)
        raw_target = entry * (1.0 + stop_pct * rr / 100.0) if side == "LONG" else entry * (1.0 - stop_pct * rr / 100.0)
        rounded_stop = state.contract.round_price(raw_stop, "down" if side == "LONG" else "up")
        rounded_target = state.contract.round_price(raw_target, "up" if side == "LONG" else "down")
        if side == "LONG":
            if rounded_stop >= entry:
                rounded_stop = raw_stop
            if rounded_target <= entry:
                rounded_target = raw_target
        else:
            if rounded_stop <= entry:
                rounded_stop = raw_stop
            if rounded_target >= entry:
                rounded_target = raw_target
        margin = abs(actual_vol) * state.contract.contract_size * entry / max(1, sizing.leverage)
        pos = Position(
            symbol=state.symbol,
            side=side,
            vol=actual_vol,
            entry_price=entry,
            leverage=sizing.leverage,
            margin=margin,
            stop=rounded_stop,
            take_profit=rounded_target,
            opened_ts=fill.ts or now_ms(),
            initial_stop=rounded_stop,
            initial_vol=actual_vol,
            peak_price=entry,
            trough_price=entry,
            strategy=signal.strategy,
            entry_score=selection.score,
            entry_reasons=(selection.reasons + ensemble.reasons)[:8],
            position_id=int(fill.raw.get("positionId") or 0),
            liquidation_price=state.contract.liquidation_price(side, entry, sizing.leverage),
            external_oid=fill.external_oid,
            mode=self.mode,
        )
        pos.set_contract_size(state.contract.contract_size)
        pos._atr = state.atr
        self.pf.open_position(pos, fill.fee)
        self.db.decision(
            Decision(
                action=f"ENTER_{side}", symbol=state.symbol, side=side,
                strategy=signal.strategy, score=selection.score,
                confidence=ensemble.confidence,
                reasons=(selection.reasons or ensemble.reasons)[:8],
                warnings=(selection.warnings + ensemble.warnings)[:6],
                stop_price=pos.stop, take_profit=pos.take_profit,
                meta={"sizing": sizing.to_dict(), "fill": {
                    "price": fill.price, "vol": fill.vol, "fee": fill.fee,
                    "order_id": fill.order_id, "external_oid": fill.external_oid,
                    "simulated": fill.simulated,
                }},
                ts=now_ms(),
            ),
            self.mode,
        )
        self.db.event(
            "INFO", "entry",
            f"{state.symbol} {side} {actual_vol:g} @ {entry:.6g} "
            f"({sizing.leverage}x, margin {margin:.4f})",
        )
        if fill.vol < sizing.vol * 0.999:
            log.warning(
                "%s: partial entry %.8f of %.8f filled",
                state.symbol, fill.vol, sizing.vol,
            )
            self.db.event("WARNING", "entry", f"{state.symbol}: partial fill {fill.vol:.8f}/{sizing.vol:.8f}")
        log.info(
            "OPEN %s %s %.8f @ %.6g | %s %dx | stop %.6g target %.6g liq %.6g | score %.2f",
            side, state.symbol, actual_vol, entry, signal.strategy, sizing.leverage,
            pos.stop, pos.take_profit, pos.liquidation_price, selection.score,
        )
        self.notifier.entry(pos, fill, selection.score, pos.entry_reasons)
        self._sync_live_account()
        return True

    # ================================================================ state
    def _log_decision(self, decision: Decision) -> None:
        try:
            self.db.decision(decision, self.mode)
        except Exception:
            pass

    def _sync_live_account(self) -> None:
        try:
            account = self.broker.account()
        except Exception as exc:
            log.debug("account sync failed: %s", exc)
            return
        self._account = account
        self.pf.balance = account.equity - self.pf.unrealized(self._prices)
        self.pf.free_margin_override = account.available
        self.pf.updated_ts = now_ms()

    def _write_state(self) -> None:
        prices = self._prices
        eq = self.pf.equity(prices)
        positions = []
        for pos in self.pf.positions.values():
            mark = prices.get(pos.symbol, pos.entry_price)
            positions.append({
                **pos.to_dict(),
                "mark": mark,
                "unrealized": pos.unrealized(mark),
                "unrealized_pct": pos.unrealized_pct(mark),
                "r_multiple": pos.r_multiple(mark),
                "liquidation_distance_pct": (
                    abs(mark - pos.liquidation_price) / mark * 100.0
                    if mark and pos.liquidation_price else 0.0
                ),
            })
        try:
            if now_ms() / 1000.0 - self._last_curve >= 30:
                self._equity_curve = self.db.equity_curve(hours=48, limit=500)
                self._last_curve = now_ms() / 1000.0
        except Exception:
            pass
        equity_curve = self._equity_curve
        state = {
            "ts": now_ms(),
            "stamp": utc_stamp(),
            "mode": self.mode,
            "started_ts": self._started_ts,
            "uptime_seconds": int((now_ms() - self._started_ts) / 1000) if self._started_ts else 0,
            "loops": self._loops,
            "engine": {
                "loop_seconds": self.loop_seconds,
                "scan_every_seconds": self.scan_every,
                "deep_symbols": self.deep_n,
                "contracts": self._contract_count,
                "primary": str(self.cfg.get("market.primary_interval", "Min5")),
                "htf": str(self.cfg.get("market.htf_interval", "Min15")),
                "entry_score": self.entry_score,
                "min_agent_confidence": self.min_agent_confidence,
            },
            "portfolio": self.pf.summary(prices),
            "account": self._account.to_dict() if self._account else None,
            "positions": positions,
            "news": self._news_view.to_dict(),
            "scan": self._latest_scan,
            "decisions": self._latest_decisions,
            "equity_curve": equity_curve,
            "stats": self.pf.stats(),
            "strategy_stats": self._safe_strategy_stats(),
            "risk": {
                "risk_per_trade_pct": self.risk.risk_pct,
                "max_positions": self.risk.max_positions,
                "max_exposure_pct": self.risk.max_exposure_pct,
                "max_margin_pct": self.risk.max_margin_pct,
                "daily_loss_limit_pct": self.risk.daily_loss_pct,
                "max_drawdown_pct": self.risk.max_drawdown_pct,
                "consecutive_loss_limit": self.risk.consecutive_limit,
                "same_setup_loss_limit": self.risk.same_setup_loss_limit,
                "leverage_mode": self.risk.leverage_mode,
                "allow_long": self.selector.allow_long,
                "allow_short": self.selector.allow_short,
            },
            "control": self.control.load().to_dict(),
        }
        try:
            atomic_write_json(self.state_path, state)
        except Exception as exc:
            log.debug("state publish failed: %s", exc)

    def _safe_strategy_stats(self) -> list[dict[str, Any]]:
        try:
            return self.db.strategy_stats()
        except Exception:
            return []

    # ================================================================ close
    def flatten(self, reason: str = "flatten") -> None:
        log.warning("flattening all positions (%s)", reason)
        for pos in list(self.pf.positions.values()):
            price = self._prices.get(pos.symbol) or pos.entry_price
            try:
                self._close_position(pos, price, reason)
            except PositionGone:
                self._position_gone(pos)
            except BrokerError as exc:
                log.error("%s: flatten failed: %s", pos.symbol, exc)
                self.db.event("ERROR", "flatten", f"{pos.symbol}: {exc}")
                self.notifier.error(f"{pos.symbol}: flatten failed: {exc}")
        self.pf.save(self.portfolio_path)
        self.db.equity(self.pf, self._prices)
        self._write_state()

    def _shutdown(self) -> None:
        eq = self.pf.equity(self._prices)
        log.info("shutting down | equity %.4f | open positions %d", eq, len(self.pf.positions))
        try:
            self.pf.save(self.portfolio_path)
            self.db.daily(self.pf)
            self.db.event("INFO", "shutdown", f"engine stopped with {len(self.pf.positions)} positions")
            self._write_state()
        except Exception:
            pass
        self.notifier.shutdown(
            self.control.load().reason or "normal shutdown", eq, len(self.pf.positions)
        )


__all__ = ["FuturesEngine"]
