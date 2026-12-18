"""Command line entry point.

    python run.py scan                 show what the bot sees right now
    python run.py paper                run 24/7 in simulation (recommended start)
    python run.py paper --cycles 1     one loop, then exit (smoke test)
    python run.py backtest --days 30   historical test
    python run.py live                 real orders (needs keys + confirmation)
    python run.py status               read the saved portfolio
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from bot.analysis import build_context
from bot.backtest import Backtester, print_detail, print_report
from bot.broker import BrokerError, build_broker
from bot.config import env_float, load_config
from bot.engine import Engine
from bot.exchange.market import MarketData
from bot.exchange.mexc import MexcClient, MexcError
from bot.journal import Journal
from bot.logging_setup import setup_logging
from bot.news import NewsEngine
from bot.portfolio import Portfolio
from bot.risk import RiskManager
from bot.strategy import Ensemble
from bot.trade_manager import TradeManager
from bot.util import fmt_usd, utc_stamp

log = logging.getLogger("main")


# ---------------------------------------------------------------------------
# wiring
# ---------------------------------------------------------------------------
def make_client(cfg) -> MexcClient:
    return MexcClient(
        api_key=os.environ.get("MEXC_API_KEY", ""),
        api_secret=os.environ.get("MEXC_API_SECRET", ""),
        base_url=cfg.get("exchange.base_url", "https://api.mexc.com"),
        timeout=int(cfg.get("exchange.request_timeout", 15)),
        recv_window=int(cfg.get("exchange.recv_window", 5000)),
        rate_limit_per_sec=int(cfg.get("exchange.rate_limit_per_sec", 8)),
    )


def build_engine(cfg, mode: str) -> Engine:
    cfg.set("mode", mode)
    client = make_client(cfg)
    market = MarketData(client)

    ensemble = Ensemble(cfg)
    risk = RiskManager(cfg)
    manager = TradeManager(cfg, ensemble)
    news = NewsEngine(cfg)

    state_dir = Path(cfg.get("engine.state_dir", "state"))
    state_dir.mkdir(parents=True, exist_ok=True)

    start_balance = env_float("PAPER_START_BALANCE", float(cfg.get("wallet.starting_balance", 1.0)))
    fee = float(cfg.get("risk.fee_pct", 0.1))

    pf = Portfolio.load(
        state_dir / f"portfolio_{mode}.json",
        starting_balance=start_balance,
        fee_pct=fee,
        mode=mode,
    )

    broker = build_broker(mode, cfg, client)

    if mode == "live":
        # trust the exchange, not the local file
        try:
            balances = client.balances()
            quote = cfg.get("exchange.quote_asset", "USDT")
            free_quote = balances.get(quote, 0.0)
            if free_quote > 0:
                pf.cash = free_quote
            log.info("live balances: %s", {k: round(v, 8) for k, v in balances.items()})
            for symbol, pos in list(pf.positions.items()):
                base = symbol.replace(quote, "")
                if base not in balances:
                    log.warning(
                        "local position %s has no %s balance on the exchange - "
                        "removing it from the book", symbol, base
                    )
                    del pf.positions[symbol]
        except MexcError as exc:
            raise SystemExit(f"could not read live balances: {exc}")

    journal = Journal(state_dir / f"trades_{mode}.db")
    return Engine(
        config=cfg,
        broker=broker,
        market=market,
        ensemble=ensemble,
        risk=risk,
        manager=manager,
        news=news,
        portfolio=pf,
        journal=journal,
        state_dir=state_dir,
    )


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_paper(args, cfg) -> int:
    engine = build_engine(cfg, "paper")
    engine.run_forever(max_loops=args.cycles)
    return 0


def cmd_live(args, cfg) -> int:
    if not args.yes_i_understand:
        print(
            "\nRefusing to start live trading.\n"
            "Live mode sends REAL orders and can lose REAL money.\n"
            "If you truly want this, re-run with:\n\n"
            "    python run.py live --yes-i-understand\n\n"
            "and make sure .env contains LIVE_TRADING_CONFIRM=YES\n"
        )
        return 2
    engine = build_engine(cfg, "live")
    engine.run_forever(max_loops=args.cycles)
    return 0


def cmd_scan(args, cfg) -> int:
    client = make_client(cfg)
    market = MarketData(client)
    ensemble = Ensemble(cfg)
    news = NewsEngine(cfg)

    snapshot = news.snapshot()
    print()
    print(f"news sentiment: {snapshot.score:+.2f} ({snapshot.label}) "
          f"from {snapshot.headline_count} headlines")
    for item in snapshot.top(3):
        print(f"  [{item.score:+.2f}] {item.title[:80]}  ({item.source})")

    symbols = [s.upper() for s in (args.symbols or cfg.get("market.symbols", []))]
    if cfg.get("market.auto_scan", True):
        for s in market.top_usdt_pairs(int(cfg.get("market.scan_top_n", 12)),
                                       float(cfg.get("market.min_quote_volume_24h", 0))):
            if s not in symbols:
                symbols.append(s)

    interval = args.interval or cfg.get("market.interval", "5m")
    limit = int(cfg.get("market.candle_limit", 300))
    warmup = int(cfg.get("strategy.warmup_bars", 210))

    print()
    print(f"{'SYMBOL':<11}{'PRICE':>12}{'REGIME':>12}{'SCORE':>8}{'ACTION':>9}  VOTES")
    print("-" * 96)
    for symbol in symbols:
        try:
            candles = market.candles(symbol, interval, limit)
            if len(candles) < warmup:
                print(f"{symbol:<11}{'':>12}{'no data':>12}")
                continue
            ctx = build_context(symbol, candles, snapshot.score)
            result = ensemble.evaluate(ctx)
            votes = " ".join(
                f"{v.name[:4]}={v.score:+.2f}" for v in result.votes
            )
            action = result.direction if not result.blocked else "BLOCKED"
            print(
                f"{symbol:<11}{ctx.price:>12.6f}{ctx.regime:>12}"
                f"{result.score:>+8.2f}{action:>9}  {votes}"
            )
        except MexcError as exc:
            print(f"{symbol:<11} error: {exc}")
    print()
    return 0


def cmd_backtest(args, cfg) -> int:
    client = make_client(cfg)
    market = MarketData(client)
    tester = Backtester(cfg)

    interval = args.interval or cfg.get("backtest.interval", "15m")
    days = args.days or int(cfg.get("backtest.days", 30))
    balance = args.balance or float(cfg.get("backtest.starting_balance", 100.0))
    configured = [s.upper() for s in cfg.get("market.symbols", [])]
    if args.symbols:
        symbols = [s.upper() for s in args.symbols]
    else:
        # each symbol takes roughly 30-60s to replay; start with the first three
        symbols = configured[:3]
        if len(configured) > 3:
            print(
                f"note: testing the first {len(symbols)} of {len(configured)} configured "
                f"symbols. Pass --symbols to choose others."
            )

    print()
    print(f"backtesting {len(symbols)} symbol(s) | interval={interval} | days={days} "
          f"| balance={fmt_usd(balance)}")
    print("downloading history from MEXC (this can take a minute)...")

    data = {}
    for symbol in symbols:
        try:
            candles = market.history(symbol, interval, days)
            if len(candles) < tester.warmup + 20:
                print(f"  {symbol}: only {len(candles)} bars, skipped")
                continue
            data[symbol] = candles
            print(f"  {symbol}: {len(candles)} bars "
                  f"({utc_stamp(candles[0].ts)} -> {utc_stamp(candles[-1].ts)})")
        except MexcError as exc:
            print(f"  {symbol}: download failed ({exc})")

    if not data:
        print("nothing to test")
        return 1

    results = tester.run_many(data, balance)
    print_report(results)
    for result in results:
        if args.detail:
            print_detail(result)
    return 0


def cmd_status(args, cfg) -> int:
    state_dir = Path(cfg.get("engine.state_dir", "state"))
    found = False
    for mode in ("paper", "live"):
        path = state_dir / f"portfolio_{mode}.json"
        if not path.exists():
            continue
        found = True
        pf = Portfolio.load(path, 0.0, 0.1, mode)
        print()
        print(f"=== {mode} ===")
        print(f"cash       {fmt_usd(pf.cash)}")
        print(f"realized   {fmt_usd(pf.realized_pnl)}")
        print(f"fees       {fmt_usd(pf.total_fees)}")
        print(f"open       {len(pf.positions)}")
        for symbol, pos in pf.positions.items():
            print(f"  {symbol:<10} qty={pos.qty:.8f} entry={pos.entry_price:.6f} stop={pos.stop:.6f}")
        stats = pf.stats({})
        print(f"trades     {stats['trades']} (win {stats['win_rate']:.0f}%, PF {stats['profit_factor']:.2f})")
        print(f"return     {stats['return_pct']:+.2f}%")
        if pf.closed:
            print("recent trades:")
            for t in pf.closed[-8:]:
                print(
                    f"  {utc_stamp(t.closed_ts)} {t.symbol:<10} "
                    f"{t.pnl:+.6f} ({t.pnl_pct:+.2f}%) {t.reason[:40]}"
                )
    if not found:
        print("no saved state yet - run 'python run.py paper' first")
    return 0


def cmd_reset(args, cfg) -> int:
    state_dir = Path(cfg.get("engine.state_dir", "state"))
    removed = []
    for path in state_dir.glob("portfolio_*.json"):
        path.unlink()
        removed.append(path.name)
    for path in state_dir.glob("trades_*.db"):
        path.unlink()
        removed.append(path.name)
    print("removed:", ", ".join(removed) if removed else "nothing")
    return 0


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="MEXC crypto trading bot (spot, long-only by default)",
    )
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("--log-level", default=None, help="DEBUG / INFO / WARNING")

    sub = parser.add_subparsers(dest="command", required=True)

    p_paper = sub.add_parser("paper", help="run in simulation (no real money)")
    p_paper.add_argument("--cycles", type=int, default=None, help="stop after N loops")
    p_paper.set_defaults(func=cmd_paper)

    p_live = sub.add_parser("live", help="run with real money")
    p_live.add_argument("--cycles", type=int, default=None)
    p_live.add_argument("--yes-i-understand", action="store_true")
    p_live.set_defaults(func=cmd_live)

    p_scan = sub.add_parser("scan", help="print current signals without trading")
    p_scan.add_argument("--symbols", nargs="*", default=None)
    p_scan.add_argument("--interval", default=None)
    p_scan.set_defaults(func=cmd_scan)

    p_bt = sub.add_parser("backtest", help="historical simulation")
    p_bt.add_argument("--symbols", nargs="*", default=None)
    p_bt.add_argument("--interval", default=None, help="1m/5m/15m/30m/60m/4h/1d")
    p_bt.add_argument("--days", type=int, default=None)
    p_bt.add_argument("--balance", type=float, default=None)
    p_bt.add_argument("--detail", action="store_true", help="show trade-by-trade detail")
    p_bt.set_defaults(func=cmd_backtest)

    p_status = sub.add_parser("status", help="show saved portfolio")
    p_status.set_defaults(func=cmd_status)

    p_reset = sub.add_parser("reset", help="delete saved paper state")
    p_reset.set_defaults(func=cmd_reset)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)

    level = args.log_level or cfg.get("engine.log_level", "INFO")
    setup_logging(cfg.get("engine.log_dir", "logs"), level)

    try:
        return args.func(args, cfg)
    except MexcError as exc:
        log.error("exchange error: %s", exc)
        return 1
    except BrokerError as exc:
        log.error("broker error: %s", exc)
        return 1
    except KeyboardInterrupt:
        print("\nstopped")
        return 130


if __name__ == "__main__":
    sys.exit(main())
