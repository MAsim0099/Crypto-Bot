"""Command line entry point for the MEXC USDT-M futures bot.

    python run_futures.py doctor              public + signed diagnostics (read-only)
    python run_futures.py live                REAL orders (keys + explicit confirmation)
    python run_futures.py scan                rank the contracts without trading
    python run_futures.py backtest --symbols BTC_USDT --days 30
    python run_futures.py backtest --walk-forward --symbols BTC_USDT
    python run_futures.py status              saved state, positions, PnL
    python run_futures.py dashboard           Flask UI on 127.0.0.1:8080
    python run_futures.py control pause|resume|stop|kill|clear|flatten
    python run_futures.py reset --yes         delete saved live state (never touches keys)

There is no paper-trading mode. The only forward-trading mode is live, and it
stays locked unless ALL of these are true:

* ``MEXC_API_KEY`` / ``MEXC_API_SECRET`` are present (trade permission, no withdrawal);
* ``LIVE_TRADING_CONFIRM=YES`` is in the environment;
* ``--yes-i-understand`` is passed on the command line;
* the preflight has no fatal failures.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from bot.logging_setup import setup_logging

from futures_bot.config import apply_overrides, load_config
from futures_bot.control import ControlStore
from futures_bot.database import Database
from futures_bot.exchange.client import MexcFuturesClient, MexcFuturesError
from futures_bot.exchange.market import MarketData
from futures_bot.preflight import Preflight, save_report
from futures_bot.util import read_json, utc_stamp

log = logging.getLogger("futures.cli")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _client(cfg, require_keys: bool = False) -> MexcFuturesClient:
    key = os.environ.get("MEXC_API_KEY", "").strip()
    secret = os.environ.get("MEXC_API_SECRET", "").strip()
    if require_keys and (not key or not secret):
        raise SystemExit(
            "MEXC_API_KEY and MEXC_API_SECRET are required.\n"
            "Copy .env.example to .env, add read+trade futures keys (never withdrawal), "
            "and restart the shell."
        )
    return MexcFuturesClient(
        api_key=key,
        api_secret=secret,
        base_url=str(cfg.get("exchange.base_url", "https://contract.mexc.com")),
        timeout=int(cfg.get("exchange.timeout", 15)),
        recv_window=int(cfg.get("exchange.recv_window", 5000)),
        rate_limit_per_sec=float(cfg.get("exchange.rate_limit_per_sec", 8)),
        max_retries=int(cfg.get("exchange.max_retries", 2)),
    )


def _state_dir(cfg) -> Path:
    path = Path(cfg.get("engine.state_dir", "futures_state"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _control(cfg) -> ControlStore:
    return ControlStore(
        cfg.get("engine.control_path", str(_state_dir(cfg) / "control.json")),
        "live",
    )


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def cmd_doctor(args, cfg) -> int:
    preflight = Preflight(cfg)
    report = preflight.run(live=True)
    print()
    print(report.summary())
    try:
        save_report(report, str(_state_dir(cfg) / "preflight.json"))
    except OSError as exc:
        log.debug("could not save preflight: %s", exc)
    print()
    if report.ok:
        print("PASS - read-only checks are green. No order has been placed.")
        return 0
    print("FAIL - resolve the fatal checks above before live trading.")
    return 1


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------
def cmd_live(args, cfg) -> int:
    from futures_bot.engine import EngineAlreadyRunning, FuturesEngine

    if not args.yes_i_understand:
        print(
            "\nRefusing to start live trading.\n"
            "Live mode sends REAL orders and can lose REAL money, including the whole balance.\n"
            "Requirements:\n"
            "  1. MEXC_API_KEY / MEXC_API_SECRET in .env (trade permission, withdrawal disabled)\n"
            "  2. LIVE_TRADING_CONFIRM=YES in .env\n"
            "  3. re-run with: python run_futures.py live --yes-i-understand\n"
        )
        return 2

    cfg.set("mode", "live")
    apply_overrides(cfg)
    preflight = Preflight(cfg).run(live=True)
    print()
    print(preflight.summary())
    if not preflight.ok:
        print("\npreflight failed - live trading refused. Fix the fatal checks above.")
        try:
            save_report(preflight, str(_state_dir(cfg) / "preflight.json"))
        except OSError:
            pass
        return 1
    engine = FuturesEngine(cfg)
    try:
        engine.run(max_cycles=args.cycles)
    except EngineAlreadyRunning as exc:
        print(f"\nRefusing to start: {exc}")
        return 1
    return 0


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------
def cmd_scan(args, cfg) -> int:
    from futures_bot.analysis.context import ContextBuilder
    from futures_bot.agents.central import CentralDecisionEngine
    from futures_bot.news import NewsEngine
    from futures_bot.scanner import Scanner
    from futures_bot.strategies import StrategySelector

    client = _client(cfg)
    market = MarketData(client, cfg)
    scanner = Scanner(market, cfg)

    print("\ndiscovering contracts...")
    contracts = market.eligible_contracts()
    print(f"{len(contracts)} eligible USDT-M crypto contracts")

    candidates = scanner.rank(market.tickers(refresh=True))
    print(f"ranked {len(candidates)} after liquidity/volatility filters")
    limit = args.limit or int(cfg.get("market.deep_n", 24))

    news = NewsEngine(cfg)
    view = news.snapshot(force=True)
    context = ContextBuilder(market, news, cfg)
    central = CentralDecisionEngine(cfg)
    selector = StrategySelector(cfg)

    print()
    header = f"{'SYMBOL':<16}{'PRICE':>13}{'SCORE':>8}{'SIDE':>7}{'REGIME':>16}{'STRAT':>20}  NOTES"
    print(header)
    print("-" * len(header))
    shown = 0
    for candidate in candidates[:limit]:
        try:
            state = context.build(candidate.symbol, view, deep=True)
            if state is None:
                continue
            ensemble = central.assess(state)
            selection = selector.select(state, ensemble)
            side = selection.side if selection.side != "NONE" else "-"
            strat = selection.signal.strategy if selection.signal else "-"
            notes = "; ".join((selection.reasons or ensemble.reasons)[:2])
            print(
                f"{candidate.symbol:<16}{candidate.price:>13.6g}"
                f"{selection.score:>8.2f}{side:>7}{state.regime:>16}{strat:>20}  {notes[:60]}"
            )
            shown += 1
        except MexcFuturesError as exc:
            print(f"{candidate.symbol:<16} exchange error: {exc}")
        except Exception as exc:  # one symbol must never kill the scan
            log.debug("scan failed for %s: %s", candidate.symbol, exc)
    print()
    print(f"{shown} symbols analysed | news {view.combined():+.2f} ({view.count} headlines)")
    print("no orders were placed")
    return 0


# ---------------------------------------------------------------------------
# backtest
# ---------------------------------------------------------------------------
def cmd_backtest(args, cfg) -> int:
    from futures_bot.backtest import Backtester

    cfg.set("mode", "backtest")
    symbols = [s.upper() for s in (args.symbols or ["BTC_USDT"])]
    days = int(args.days or cfg.get("backtest.days", 30))
    balance = float(args.balance or cfg.get("backtest.balance", 1.0))
    interval = args.interval or str(cfg.get("backtest.interval", "Min5"))

    tester = Backtester(cfg, _client(cfg))
    print()
    if args.walk_forward:
        print(f"walk-forward | {', '.join(symbols)} | days={days} | balance={balance} | {interval}")
        out = tester.walk_forward(symbols, days=days, balance=balance, interval=interval)
        for fold in out["folds"]:
            if "error" in fold:
                print(f"  {fold.get('symbol'):<12} {fold['error']}")
            else:
                print(
                    f"  {fold['symbol']:<12} fold {fold['fold']} "
                    f"PnL {fold['net_pnl']:+.4f} ({fold['return_pct']:+.2f}%) "
                    f"trades {fold['trades']} PF {fold['profit_factor']:.2f} "
                    f"DD {fold['max_drawdown_pct']:.1f}%"
                )
        print(f"  profit-factor degradation: {out.get('profit_factor_degradation')}")
        return 0

    if args.sensitivity:
        print(f"sensitivity | {symbols[0]} | days={days} | {interval}")
        for row in tester.sensitivity(symbols[0], days=days, balance=balance, interval=interval):
            if "error" in row:
                print(f"  error: {row['error']}")
            else:
                print(
                    f"  entry>={row['entry_score']:.2f}  PnL {row['net_pnl']:+.4f} "
                    f"trades {row['trades']} PF {row['profit_factor']:.2f} "
                    f"win {row['win_rate']:.0f}% DD {row['max_drawdown_pct']:.1f}%"
                )
        return 0

    print(f"backtest | {', '.join(symbols)} | days={days} | balance={balance} | {interval}")
    result = tester.run(symbols, days=days, balance=balance, interval=interval, verbose=True)
    summary = result["summary"]
    print()
    print(f"symbols tested      {summary['symbols']}")
    print(f"starting balance    {summary['starting_balance']:.4f} USDT")
    print(f"ending equity       {summary['ending_equity']:.4f} USDT")
    print(f"net PnL             {summary['net_pnl']:+.4f} ({summary['return_pct']:+.2f}%)")
    print(f"trades              {summary['trades']}")
    print(f"win rate            {summary['win_rate']:.1f}%")
    print(f"profit factor       {summary['profit_factor']:.2f}")
    print(f"worst drawdown      {summary['worst_drawdown_pct']:.1f}%")
    print(f"fees / funding      {summary['fees']:.4f} / {summary['funding']:.4f}")
    print()
    for row in result["symbols"]:
        if row.get("skipped_reason"):
            print(f"  {row['symbol']:<12} skipped: {row['skipped_reason']}")
        else:
            print(
                f"  {row['symbol']:<12} {row['net_pnl']:+.4f} ({row['return_pct']:+.2f}%) "
                f"trades {row['trades']} PF {row['profit_factor']:.2f} "
                f"DD {row['max_drawdown_pct']:.1f}%"
            )
    print()
    print("Backtests are evidence, not a promise. Re-run walk-forward before trusting any parameter.")
    return 0


# ---------------------------------------------------------------------------
# status / control / reset
# ---------------------------------------------------------------------------
def cmd_status(args, cfg) -> int:
    state_dir = _state_dir(cfg)
    state = read_json(state_dir / "live_state.json", None)
    print()
    if state:
        pf = state.get("portfolio", {})
        print(f"engine        {state.get('mode', '?')} | loops {state.get('loops', 0)} | "
              f"updated {utc_stamp(int(state.get('ts', 0)))}")
        print(f"equity        {pf.get('equity', 0):.4f} USDT")
        print(f"available     {pf.get('available', 0):.4f} USDT")
        print(f"unrealized    {pf.get('unrealized', 0):+.4f} USDT")
        print(f"day PnL       {pf.get('realized_today', 0):+.4f} USDT "
              f"({pf.get('trades_today', 0)} trades)")
        print(f"drawdown      {pf.get('drawdown_pct', 0):.2f}%")
        positions = state.get("positions") or []
        print(f"positions     {len(positions)}")
        for pos in positions:
            print(
                f"  {pos.get('symbol'):<14} {pos.get('side'):<5} vol={pos.get('vol')} "
                f"entry={pos.get('entry_price'):.6g} mark={pos.get('mark', 0):.6g} "
                f"uPnL={pos.get('unrealized', 0):+.4f} "
                f"R={pos.get('r_multiple', 0):+.2f} lev={pos.get('leverage')}x"
            )
        control = state.get("control") or {}
        print(f"control       running={control.get('running')} paused={control.get('paused')} "
              f"kill={control.get('kill_switch')}")
    else:
        print("no published state yet - run 'python run_futures.py live' first")

    db_path = cfg.get("engine.db_path", str(state_dir / "futures.db"))
    if Path(db_path).exists():
        db = Database(db_path)
        try:
            stats = db.trade_stats()
            print()
            print(f"history       {stats.get('trades', 0)} trades | "
                  f"win {stats.get('win_rate', 0):.1f}% | "
                  f"PF {stats.get('profit_factor', 0):.2f} | "
                  f"net {stats.get('net_pnl', 0):+.4f} USDT")
            for row in db.recent_trades(8):
                print(
                    f"  {utc_stamp(int(row.get('ts', 0)))} {row.get('symbol'):<14} "
                    f"{row.get('side'):<5} {row.get('pnl', 0):+.4f} "
                    f"({row.get('pnl_pct', 0):+.1f}%) {str(row.get('reason', ''))[:44]}"
                )
        finally:
            db.close()
    return 0


def cmd_control(args, cfg) -> int:
    store = _control(cfg)
    action = args.action
    if action == "pause":
        state = store.pause("cli")
    elif action == "resume":
        state = store.resume("cli")
    elif action == "stop":
        state = store.stop("cli")
    elif action == "kill":
        state = store.kill("cli emergency shutdown")
    elif action == "clear":
        state = store.clear_kill()
    elif action == "flatten":
        state = store.update(flatten_requested=True, reason="cli flatten")
    else:
        print(f"unknown action {action}")
        return 2
    print(json.dumps(state.to_dict(), indent=2))
    return 0


def cmd_reset(args, cfg) -> int:
    if not args.yes:
        print(
            "This deletes the saved portfolio, live state, control state and database "
            "in the state directory. API keys are untouched.\n"
            "Re-run with --yes if that is what you want."
        )
        return 2
    state_dir = _state_dir(cfg)
    removed = []
    for name in (
        "portfolio.json", "live_state.json", "control.json", "overrides.json",
        "futures.db", "futures.db-wal", "futures.db-shm", "preflight.json",
    ):
        path = state_dir / name
        if path.exists():
            try:
                path.unlink()
                removed.append(name)
            except OSError as exc:
                print(f"could not remove {name}: {exc}")
    print("removed:", ", ".join(removed) if removed else "nothing")
    return 0


def cmd_dashboard(args, cfg) -> int:
    from futures_bot.dashboard import Dashboard

    dashboard = Dashboard(cfg)
    dashboard.run(host=args.host, port=args.port, debug=args.debug)
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_futures.py",
        description="MEXC USDT-M futures scalping bot (long/short, isolated margin)",
    )
    parser.add_argument("--config", default="futures_bot/config.yaml", help="path to config.yaml")
    parser.add_argument("--log-level", default=None, help="DEBUG / INFO / WARNING")
    parser.add_argument("--state-dir", default=None, help="override engine.state_dir (e.g. futures_state_test)")

    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="read-only connectivity and permission checks")
    p_doctor.set_defaults(func=cmd_doctor)

    p_live = sub.add_parser("live", help="REAL orders - requires explicit confirmation")
    p_live.add_argument("--cycles", type=int, default=None)
    p_live.add_argument("--yes-i-understand", action="store_true")
    p_live.set_defaults(func=cmd_live)

    p_scan = sub.add_parser("scan", help="rank contracts and print signals without trading")
    p_scan.add_argument("--limit", type=int, default=None, help="how many candidates to analyse")
    p_scan.set_defaults(func=cmd_scan)

    p_bt = sub.add_parser("backtest", help="historical simulation")
    p_bt.add_argument("--symbols", nargs="*", default=None)
    p_bt.add_argument("--days", type=int, default=None)
    p_bt.add_argument("--balance", type=float, default=None)
    p_bt.add_argument("--interval", default=None, help="Min1 / Min5 / Min15 / ...")
    p_bt.add_argument("--walk-forward", action="store_true")
    p_bt.add_argument("--sensitivity", action="store_true")
    p_bt.set_defaults(func=cmd_backtest)

    p_status = sub.add_parser("status", help="show saved state and trade history")
    p_status.set_defaults(func=cmd_status)

    p_control = sub.add_parser("control", help="pause/resume/stop/kill/flatten the engine")
    p_control.add_argument("action", choices=["pause", "resume", "stop", "kill", "clear", "flatten"])
    p_control.set_defaults(func=cmd_control)

    p_reset = sub.add_parser("reset", help="delete saved state (keys untouched)")
    p_reset.add_argument("--yes", action="store_true")
    p_reset.set_defaults(func=cmd_reset)

    p_dash = sub.add_parser("dashboard", help="run the Flask dashboard")
    p_dash.add_argument("--host", default=None)
    p_dash.add_argument("--port", type=int, default=None)
    p_dash.add_argument("--debug", action="store_true")
    p_dash.set_defaults(func=cmd_dashboard)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.state_dir:
        state_dir = Path(args.state_dir)
        cfg.set("engine.state_dir", str(state_dir))
        cfg.set("engine.db_path", str(state_dir / "futures.db"))
        cfg.set("engine.control_path", str(state_dir / "control.json"))
    level = args.log_level or cfg.get("engine.log_level", "INFO")
    setup_logging(cfg.get("engine.log_dir", "futures_logs"), level, name="futures")
    try:
        return args.func(args, cfg)
    except MexcFuturesError as exc:
        log.error("exchange error: %s", exc)
        return 1
    except KeyboardInterrupt:
        print("\nstopped")
        return 130


if __name__ == "__main__":
    sys.exit(main())
