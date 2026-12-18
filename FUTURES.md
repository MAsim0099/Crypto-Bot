# MEXC USDT-M Futures Bot

An autonomous, real-money-capable scalping engine for **MEXC USDT-M perpetual
futures**. It scans every eligible contract, can go long or short, sizes every
trade from the stop distance, asks the exchange for the highest safe leverage,
uses isolated margin, and refuses trades that the risk engine cannot justify.

This is the futures system. The original spot bot (`bot/`, `run.py`) is separate
and untouched; the two can run side by side with different API keys.

```
python run_futures.py doctor                 read-only health + permission checks
python run_futures.py scan                   rank the whole market, place nothing
python run_futures.py backtest --symbols BTC_USDT --days 30
python run_futures.py dashboard              Flask UI (127.0.0.1:8080)
python run_futures.py live --yes-i-understand   REAL orders (locked by default)
```

---

## 1. Read this first

### 1.1 One USDT is a test balance, not a trading balance

| Constraint | Reality on MEXC futures |
|---|---|
| Minimum order | Often 1 contract. BTC at 60,000 with 0.0001 BTC/contract = **6 USDT notional**. |
| Minimum margin | At 500x that is ~0.012 USDT, but the **minimum quantity** is the real wall. |
| Fees | ~0.01–0.02% per side on majors; higher on small caps. |
| $1 account | Can trade only contracts whose minimum notional is under ~1 USDT *and* whose minimum risk fits 2% of equity. |
| Outcome | Most symbols will be **skipped**. The bot does not force trades to look busy. |

With 1 USDT the engine will frequently answer "exchange minimum is X contracts,
risk exceeds tolerance" and stay flat. That is the correct behaviour. It does
not invent leverage, does not ignore the stop, and does not round the position
up beyond `risk.min_contract_risk_tolerance`.

### 1.2 No order is placed until you authorize it

Live mode requires **all** of:

1. `MEXC_API_KEY` and `MEXC_API_SECRET` in `.env` (futures read + trade, **no withdrawal**);
2. `LIVE_TRADING_CONFIRM=YES` in `.env`;
3. `python run_futures.py live --yes-i-understand`;
4. a preflight with zero fatal failures.

Until you explicitly authorize live deployment, use `scan`, `backtest` and
`doctor`. There is no paper-trading mode. Nothing in this repository places a
real order by itself.

---

## 2. Architecture

```
run_futures.py            CLI: doctor / live / scan / backtest / status / dashboard / control
futures_bot/
  config.py               defaults, YAML + env merge, validation, dashboard overrides
  models.py               Contract, Ticker, Candle, Position, Fill, TradeRecord, ...
  exchange/client.py      signed MEXC futures REST client (HMAC, rate limit, ambiguity handling)
  exchange/market.py      contract discovery, bulk tickers, klines, depth, funding, OI
  analysis/indicators.py  EMA/RSI/MACD/ATR/BB/ADX/Stoch/Supertrend/Donchian/VWAP/OBV/...
  analysis/structure.py   swings, BOS, MSS, liquidity sweeps, FVG, order blocks, premium/discount
  analysis/patterns.py    candlestick patterns and bias
  analysis/regime.py      trend / volatility / liquidity / risk regime + strategy hints
  analysis/context.py     assembles a complete MarketState per symbol
  news.py                 RSS macro+crypto scoring, fear & greed, DXY, US10Y
  agents/                 7 independent analysts + central ensemble
  strategies.py           12 strategies + regime-aware selector
  risk.py                 leverage choice, stop-based sizing, liquidation checks, entry veto
  portfolio.py            accounting, partial exits, daily stats, persistence
  execution.py            LiveBroker + BacktestBroker (externalOid idempotency, confirmation, reconcile)
  trade_manager.py        stop, target, trail, breakeven, profit lock, time/regime/news exits
  scanner.py              full-market ranking, new-listing flag, delisting safety
  engine.py               the autonomous loop (scan -> agents -> strategy -> risk -> execute)
  database.py             SQLite: trades, decisions, orders, equity, events, scans, daily, meta
  control.py              durable control file (pause/resume/stop/kill/flatten)
  notifications.py        Telegram with secret scrubbing
  preflight.py            read-only diagnostics, fatal vs warning
  backtest.py             event-driven backtest, walk-forward, sensitivity
  dashboard.py            Flask dashboard (reads state + DB, writes control/overrides)
  templates/, static/     dashboard UI
  config.yaml             tuned defaults (comments inline)
tests/test_futures.py     offline tests with a fake MEXC client
```

Data flow for one cycle (default every 3 s; scan every 45 s):

```
control file -> tickers -> reconcile (live) -> manage open positions
             -> scan all eligible contracts (1 bulk ticker call)
             -> deep-analyse shortlist (candles, depth, funding, news)
             -> 7 agents -> 12 strategies -> selector -> risk veto
             -> order + externalOid confirmation -> portfolio -> SQLite -> dashboard -> Telegram
```

---

## 3. Install

```powershell
cd "C:\Users\Muhammad Asim\Crypto Bot"
python -m pip install -r requirements.txt
copy .env.example .env
# edit .env, add keys only when you are ready
```

Python 3.10+ is required (the code uses `X | None` type syntax). Current local
interpreter: Python 3.13 with `requests`, `PyYAML`, `python-dotenv`, `Flask`.

Optional: `websocket-client` if you later add a WebSocket feed. The current
engine is REST-polling by design so that every fill is confirmed by an explicit
order lookup.

---

## 4. API keys

1. MEXC → API management → create a key.
2. Enable **futures read** and **futures trade**. Do **not** enable withdrawal.
3. Restrict by IP if available.
4. Put the values in `.env`:

```dotenv
MEXC_API_KEY=...
MEXC_API_SECRET=...
LIVE_TRADING_CONFIRM=          # leave empty until you authorize live trading
```

Keys are read from the environment only. They are never written to YAML, SQLite,
logs or the dashboard. The notifier scrubs them from every message.

---

## 5. Configuration

`futures_bot/config.yaml` is fully commented. The most important knobs:

| Key | Default | Meaning |
|---|---|---|
| `market.primary_interval` | `Min5` | signal timeframe |
| `market.htf_interval` | `Min15` | higher-timeframe confirmation |
| `market.loop_seconds` | `3` | position management cadence |
| `market.scan_every_seconds` | `45` | full-market scan cadence |
| `risk.risk_per_trade_pct` | `0.5` | equity risked at the stop |
| `risk.max_positions` | `10` | maximum simultaneous positions (other risk caps may limit the actual count) |
| `risk.max_margin_pct` | `30` | margin cap |
| `risk.daily_loss_limit_pct` | `20` | daily loss veto |
| `risk.max_drawdown_pct` | `70` | peak-to-trough veto |
| `risk.max_trades_per_day` | `0` | daily trade-count cap; `0` means unlimited |
| `risk.leverage_mode` | `max` | request contract maximum, then reduce to the highest stop/liquidation-safe leverage |
| `risk.margin_mode` | `cross` | share available futures collateral across positions; losses can affect the shared balance |
| `risk.liquidation_buffer` | `0.45` | stop must be well before liquidation |
| `strategy.entry_score` | `0.42` | composite entry threshold |
| `strategy.disabled_strategy_sides` | `liquidity_sweep:LONG`, `trend_pullback:SHORT` | historically losing combinations held out pending better results |
| `strategy.allow_long/short` | `true` | both directions enabled |

Position management trails the stop from post-entry favorable candle extremes.
At `0.75R` it can move to fee-buffered breakeven and begin ATR trailing; at
`1R` it locks 65% of the best favorable move. When the stop tightens, the
take-profit may extend by the configured reward:risk distance beyond that
protected stop. The exchange disaster stop is a wider, static backup; the
in-process manager controls the moving levels.

Before an entry, the backtest gate checks up to 30 days of candles and requires
at least 25 overall trades, at least a 40% win rate, positive net PnL, and a
dynamic profit-factor threshold. PF must be above 1.0; the requirement rises
for a small strategy/side sample and can receive a bounded discount for a
strong score and confidence, but never below 1.0. Strategy,
side, and strategy-side samples have their own minimum counts and 40% win-rate
floors.
It also requires sufficient profitable history for the exact strategy and side
being proposed; insufficient history blocks the entry. This is a conservative
filter, not a guarantee: live fills, gaps, changing markets and model error can
still produce losses.

Position sizing is **stop-distance based**:

```
risk_amount  = equity * risk_per_trade_pct
contracts    = risk_amount / (stop_distance * contract_size)
```

Leverage only changes margin. If the exchange maximum would liquidate before the
stop, the risk engine steps down to the highest safe leverage. If even that
cannot keep the stop clear of liquidation, the trade is rejected.

Tokenised equities/ETFs/metals/indices are excluded by `conceptPlate` metadata
(`mc-trade-zone-Stock`, `tradfi`, `ETF`, `stockindex`, ...) and by keyword, because
they gap outside exchange hours.

---

## 6. Commands

### Doctor (always run this first)

```powershell
python run_futures.py doctor
```

Checks connectivity, clock skew, contract metadata, signed account access,
balance, position mode, leverage config, the kill-switch path and the live
confirmation switch. With no keys it reports the signed checks as warnings and
still exits non-zero, because this bot only trades live. Saves
`futures_state/preflight.json`.

### No paper mode

There is no forward-testing or simulated-trading mode. Use `backtest` on
historical candles and `scan` to inspect live decisions. Those paths never send
an order.

### Scan

```powershell
python run_futures.py scan --limit 30
```

Ranks the whole eligible universe without placing orders and prints the selected
strategy, side, score and regime for the shortlist.

### Backtest

```powershell
python run_futures.py backtest --symbols BTC_USDT ETH_USDT --days 30 --balance 25
python run_futures.py backtest --symbols BTC_USDT --days 60 --walk-forward
python run_futures.py backtest --symbols BTC_USDT --days 30 --sensitivity
```

The backtester uses the same agents, strategies, risk manager, trade manager and
portfolio accounting as live. Stops/targets are checked intrabar, the stop wins
when both are touched, entries pay taker fees plus slippage, and funding is
applied at settlement. Walk-forward answers the only question that matters:
*does the edge survive on data it was not tuned on?*

### Status / control

```powershell
python run_futures.py status
python run_futures.py control pause
python run_futures.py control resume
python run_futures.py control stop
python run_futures.py control kill        # stop + flatten on the next engine loop
python run_futures.py control clear
python run_futures.py control flatten
```

`--state-dir <path>` (before the subcommand) isolates a run, for example
`python run_futures.py --state-dir futures_state_test live --cycles 1`. Use it to
test on a separate book without touching saved state.

### Dashboard

```powershell
python run_futures.py dashboard
# http://127.0.0.1:8080
```

The dashboard shows equity, available margin, positions with R multiple and
liquidation distance, scanner ranking, decisions, events, trade history, news
and effective risk limits. It can pause/resume/stop, request a flatten, trigger
the emergency kill switch, and edit whitelisted risk overrides.

Set `DASHBOARD_PASSWORD` before binding to anything other than `127.0.0.1`; the
dashboard refuses to bind wide without it.

---

## 7. Execution guarantees (live)

* **Idempotency** - every order carries `externalOid = fb + 30 hex chars`
  (32-char MEXC limit).
* **No blind retries** - if an order POST has an ambiguous outcome (timeout,
  connection reset), the broker looks the order up by `externalOid` and never
  resubmits. If it cannot be found, it aborts loudly instead of risking a
  duplicate.
* **Fill confirmation** - a fill is booked only when `state == 3` (completed)
  with `dealVol > 0`, or when a cancelled/invalid order still reports a partial
  `dealVol`.
* **Partial fills** - accepted at the filled size; the remainder is cancelled on
  timeout. The position is booked at the real average price and real fees.
* **Closing** - uses the exchange `positionId` when known; "position does not
  exist" becomes `PositionGone`, which removes the local position and alerts
  instead of inventing PnL.
* **Stop-exit IOC cancellation** - close orders use a wider price collar
  (`exchange.exit_slippage_bps`, default 100 bps) so stops fill at the book
  instead of being cancelled. If MEXC returns errorCode 18 (IOC_CANCEL) with
  zero filled volume, the broker immediately retries once with
  `exchange.exit_retry_slippage_bps` (default 300 bps) under a new
  `externalOid`. A positive partial fill is booked and never retried.
* **Reconciliation** - every 10 s the engine compares local positions with
  `open_positions` and the USDT equity. It imports untracked exchange positions
  with a protective stop, adjusts sizes, and reports balances it does not own.
* **Restart recovery** - positions, balance, daily stats and trade history are
  persisted; on restart the exchange is reconciled before any new order.
* **Disaster stop** - tighter ATR/breakeven stops are managed in-process.
  `exchange.attach_stop_loss: true` also attaches a wider exchange-side backup
  at `stop_distance * disaster_stop_mult` if the manager process stops; it is
  not the moving stop and may fill with slippage.

Order states: `1` uninformed, `2` uncompleted, `3` completed, `4` cancelled,
`5` invalid. Side codes: `1` open long, `2` close short, `3` open short,
`4` close long.

---

## 8. Risk controls

| Control | Behaviour |
|---|---|
| Per-trade risk | stop-distance sizing, capped by equity risk |
| Exchange minimum | rounds up only within `min_contract_risk_tolerance`, else skips |
| Liquidation | stop must sit before liquidation with `liquidation_buffer` |
| Daily loss | `daily_loss_limit_pct` vetoes new entries (measured against live day-start equity) |
| Drawdown | `max_drawdown_pct` vetoes new entries |
| External transfers | deposits/withdrawals are read from MEXC transfer history and excluded from drawdown and the day-start baseline (`net_withdrawals` in `portfolio.json`), so moving money in or out neither creates nor hides a loss |
| Runtime overrides | dashboard `overrides.json` changes rebuild risk/selector on the next engine loop |
| Consecutive losses | `consecutive_loss_limit` + cooldown; the streak lock resets at UTC day rollover |
| Repeated stop-outs | `same_setup_loss_limit` (default 1) blocks the identical symbol + strategy + side for the rest of the UTC day after that many consecutive stop-outs today; 0 disables. A win or any non-stop exit resets the streak. |
| Manual/external closes | if a local position vanishes on MEXC (closed by hand or exchange-side), reconcile books the closing fill(s) from exchange order history instead of silently dropping the trade |
| Exposure | aggregate notional and per-symbol caps |
| Margin | `max_margin_pct` and free-margin buffer |
| Funding | refuses to pay extreme funding, exits when against the position near settlement |
| Stops/targets | hard stop; stop trails favorable candle extremes by ATR, moves to break-even/profit lock, and target extends only when the stop tightens |
| Time | `max_hold_bars` prevents a scalp becoming a bag |
| News | shock detection can force an exit; news cannot open a trade alone |
| Kill switch | control file + dashboard + CLI, flattens on the next loop |

---

## 9. Database

SQLite at `futures_state/futures.db` (WAL enabled). Tables:

| Table | Contents |
|---|---|
| `trades` | every closed trade: entry/exit, PnL, fees, funding, reason, mode |
| `orders` | every confirmed fill: external oid, order id, volume, price, fee |
| `decisions` | entry/exit/risk decisions with reasons and metadata |
| `equity` | time series of equity, balance, margin, exposure, drawdown |
| `events` | startup, shutdown, reconciliation, errors, risk vetoes |
| `scans` | latest ranked candidates (kept 3 days) |
| `daily` | per-day PnL, trades, fees |
| `meta` | last published state and small key/value data |

Everything is parameterised SQL. The data-access layer is thin, so moving to
PostgreSQL means changing the connection and placeholder style, not the schema
concepts.

---

## 10. Telegram (optional)

```dotenv
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

Set `telegram.enabled: true` in `config.yaml`. Messages cover entries, exits,
PnL, leverage, stops, liquidation price, news shocks, risk vetoes, errors,
reconnects and restarts. Secrets are scrubbed and messages are rate-limited.

---

## 11. Live deployment checklist

1. `python -m unittest discover -s tests -v` - all green.
2. `python run_futures.py doctor` - PASS with keys in place.
3. Backtest and walk-forward the symbols you intend to trade, and read the decisions/events.
4. Confirm the account has enough USDT for the **minimum quantity**, not just margin.
5. Set `LIVE_TRADING_CONFIRM=YES`, keep withdrawal disabled.
6. Start with the smallest position the exchange allows.
7. Watch the first fill in MEXC and in the dashboard; confirm the `externalOid`
   appears in MEXC order history.
8. Keep `python run_futures.py dashboard` open and the kill switch within reach.

**No live order has been placed. Steps 1 and 3 were run offline; keys are still missing.**

---

## 12. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `401` / `Signature error` | clock skew, wrong key, wrong recv window | sync Windows time, re-check `.env`, `doctor` |
| `602` / permission error | key lacks futures trade permission | recreate key with futures read+trade |
| `6005` / contract not available | delisted, hidden or api-blocked | scanner already excludes it; refresh contracts |
| Order rejected, `state 5` | price outside limits, leverage changed, position mode mismatch | read the exchange error code; broker logs it |
| `PositionGone` | position closed manually or liquidated | verify in MEXC history; local state is removed |
| "exchange minimum is X contracts" | 1 USDT cannot meet minimum risk | expected; fund the account or pick cheaper contracts |
| Dashboard 401 | `DASHBOARD_PASSWORD` set | log in at `/login` |
| No Telegram messages | token/chat id missing or `telegram.enabled` false | set both env vars and enable |
| Engine stops immediately | control file `running=false` or kill switch | `python run_futures.py control clear` |
| Order endpoint "under maintenance" in docs | MEXC docs sometimes lag production | verify with a tiny live order only after authorization |

---

## 13. Security

* Credentials only in `.env` / environment, never in source, YAML, DB, logs or UI.
* API key: futures read + trade, **withdrawal disabled**, IP whitelist if possible.
* Dashboard binds to loopback by default and refuses wide binding without a password.
* Control and override files are written atomically; the engine re-reads them each loop.
* SQL is parameterised; JSON is encoded explicitly; no `eval`.
* Order submission is idempotent and ambiguous outcomes are resolved by lookup.
* Kill switch and flatten are durable across dashboard/engine restarts.

---

## 14. Tests

```powershell
python -m unittest discover -s tests -v
```

`tests/test_futures.py` covers portfolio accounting, partial exits, risk sizing
and leverage reduction, live order confirmation, ambiguous POST lookup, partial
fills, rejection, `PositionGone`, scanner filters, SQLite round-trips and
preflight with a fake MEXC client. No network and no real orders.

---

## 15. Known limitations

* **No paper mode** - the only forward-trading mode is live. Validate ideas with
  `backtest`, walk-forward and `scan`; the backtester uses a private simulated
  fill engine that is never reachable from the live loop.
* **Order endpoints** are documented by MEXC as "under maintenance" on the public
  docs page at times. The client implements the documented paths; verify with a
  minimal live order only after authorization.
* **REST polling, not WebSocket** - simpler and easier to audit, but slower than
  a push feed. `websocket-client` is not installed.
* **Stops are in-process by default** - if the engine dies between cycles the
  exchange does not hold a resting stop. Enable `exchange.attach_stop_loss` for a
  wide disaster stop, keep the process supervised, and use the kill switch.
* **News history is not available**, so backtests underweight the news agent.
* **No public long/short ratio or liquidation feed** - MEXC does not expose those
  datasets on the public futures REST API (the paths return 403). The futures
  agent therefore uses funding, open interest change, basis, turnover and the
  depth book. Liquidation *price* for your own position is computed from the
  contract's maintenance margin and is checked on every entry.
* **Backtests are optimistic** about queue position and pessimistic about
  intrabar order; treat them as filters, not forecasts.
* **SQLite** suits one process; a second engine writing the same DB is refused by
  an exclusive lock on `futures_state/engine.lock`.
* **Tokenised equities** are excluded by metadata and keywords; if MEXC adds a
  new plate name, extend `Contract.is_tokenised_equity`.
* **1 USDT** cannot trade most contracts. That is an exchange constraint, not a bug.

---

## 16. File map

| File | Purpose |
|---|---|
| `run_futures.py` | CLI entry point |
| `futures_bot/config.yaml` | tuned configuration |
| `.env.example` | credentials and safety switches |
| `futures_state/` | portfolio, control, overrides, SQLite, published state |
| `futures_logs/` | rotating logs |
| `tests/test_futures.py` | offline test suite |
| `run-futures-live.bat` | Windows launcher (live, asks you to type YES) |
| `run-futures-dashboard.bat` | Windows launcher (dashboard) |
