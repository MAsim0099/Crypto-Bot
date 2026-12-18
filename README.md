# Crypto Trading Bot for MEXC

> **Futures bot:** the USDT-M perpetual futures system (long/short, isolated
> margin, leverage, liquidations) lives in `futures_bot/` and is documented in
> **[FUTURES.md](FUTURES.md)**. It is separate from the spot bot below and does
> not place any order until explicitly authorized.

A spot trading bot that runs 24/7 on MEXC, blends seven independent strategy
"schools" into one conviction score, scores crypto news sentiment, manages every
open trade with a full exit playbook, and ships with a paper-trading mode so you
can watch it work before any real money is involved.

```
python run.py scan        ->  what the bot sees right now
python run.py paper       ->  run it 24/7 in simulation
python run.py backtest    ->  test it on real MEXC history
python run.py live        ->  real orders (locked behind two confirmations)
```

---

## 1. Read this first (the honest part)

I built the complete bot you asked for. But two facts will decide whether it
makes or loses money, and neither can be coded around:

### 1.1 A $1 wallet cannot really trade on MEXC

| Constraint | Reality |
|---|---|
| Minimum spot order | **1 USDT** (market orders in whole USDT on MEXC) |
| Fee | ~0.1% per side = **0.2% round trip** |
| With $1 | The first order takes the entire wallet. Nothing is left for fees, slippage or a second position. |
| Position sizing | 1.5% risk of $1 = $0.015. At a 1% stop that implies a $1.50 position - more than the wallet holds. |
| Partial exits | Impossible. You cannot split a 1 USDT position into two valid orders. |
| Diversification | None. One coin, 100% of capital. |

**So the bot treats $1 as a paper-trading balance** (that is what `config.yaml`
ships with). In paper mode it works: the simulated floor is 0.1 USDT, so you can
watch entries, partial take-profits, breakeven stops and trailing exits happen
with a $1 wallet.

For **live** trading you want at least **$50** for a single position and
**$100-$500** to run the 3-position watchlist with proper risk sizing. The bot
enforces the exchange minimum at order time and logs a clear message when the
wallet is too small. It will never send an order the exchange would reject.

### 1.2 No bot can promise profit

This is not a money printer. It is a disciplined, risk-managed system. The
strategies are real and the backtester is honest (next-bar fills, fees,
slippage, worst-case intrabar stop ordering), but:

- It is **long-only** (MEXC spot cannot short). In a falling market the best it
  can do is stay out or lose less than holding.
- The data available when this was built was a **severe bear market**
  (BTC -40% over 240 days). See the results in section 9 - the bot lost a
  little while the market lost a lot, and made +13% on an uptrend.
- Parameters were sanity-checked, not curve-fitted. You should re-run the
  backtest yourself and paper trade for at least two weeks before going live.

---

## 2. What you got

**Trading brain**
- 7 strategy schools: higher-timeframe trend, trend, momentum, mean reversion,
  breakout, volume/OBV, news sentiment.
- Regime detection (trend up/down, range, high volatility, neutral). Strategy
  weights change per regime - like a discretionary trader switching playbooks.
- Ensemble conviction score in `[-1, +1]` with per-trade reasoning stored.

**Trade management ("closes trades in profit by itself")**
- ATR-based initial stop, take-profit ladder at 1R / 2.5R / 4R.
- Partial exits (50% at 1R, 30% at 2.5R) and a runner.
- Stop moves to breakeven after +1R - a winner can no longer become a loser.
- Chandelier trailing stop on the runner.
- Profit lock: a trade that reached +2R and gives back half of its peak is closed.
- Exits when the thesis dies: signal flip, momentum decay, news shock, time stop.

**Risk management**
- Risk-per-trade sizing from the stop distance, capped by position %, exposure %
  and available cash.
- Daily loss limit, optional daily profit target, max trades/day, max positions.
- Cooldowns after a loss and after any exit.
- Fee-aware filter: refuses trades whose first target does not clear round-trip
  costs.
- Never buys against a clearly falling higher timeframe.

**News sentiment**
- 5 public RSS feeds (CoinDesk, Cointelegraph, Decrypt, CryptoSlate, Google News).
- Crypto-tuned lexicon with negation handling, intensity boost and source trust.
- Recency-weighted aggregate in `[-1, +1]`; extreme negative sentiment blocks new
  entries and can close open trades to protect profit.

**Infrastructure**
- Paper broker and live MEXC broker behind the same interface.
- JSON state persistence (restart-safe) + SQLite journal of every trade and
  equity point.
- Event-driven backtester that reuses the *same* engine classes as production.
- 22 unit tests, no network required.

---

## 3. Quick start (Windows)

Requirements: Python 3.10+ and an internet connection.

```powershell
# from the project folder
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 1. see what the bot sees right now (no orders)
.venv\Scripts\python.exe run.py scan

# 2. simulate on real market data for a few loops
.venv\Scripts\python.exe run.py paper --cycles 3

# 3. backtest on real MEXC history
.venv\Scripts\python.exe run.py backtest --symbols BTCUSDT ETHUSDT --interval 15m --days 30

# 4. run it 24/7 in paper mode
.\run-paper.bat
```

`run-paper.bat` creates the venv and `.env` for you if they are missing, then
restarts the bot automatically if it ever stops.

---

## 4. How it decides

```
                 +---------------------------+
   MEXC klines ->|  indicators + regime      |-> trend / range / high_vol
   (5m, 15m..)   |  (EMA, RSI, MACD, ADX,    |
                 |   BB, ATR, Donchian, ...)  |
                 +-------------+-------------+
                               |
   RSS news --> sentiment ------+--> MarketContext
                               |
                 +-------------v-------------+
                 |   Ensemble (7 schools)     |--> score in [-1, +1]
                 |  weights by regime         |--> blocked? why?
                 +-------------+-------------+
                               |
              score >= threshold & not blocked?
                               |
                 +-------------v-------------+
                 |  RiskManager               |--> size, stop, targets
                 |  daily limits, cooldowns   |
                 +-------------+-------------+
                               |
                 +-------------v-------------+
                 |  TradeManager              |--> HOLD / MOVE_STOP /
                 |  manages every open trade  |    PARTIAL / EXIT
                 +-------------+-------------+
                               |
                 PaperBroker / LiveBroker  -> fills, fees, journal
```

Each loop (default every 60 seconds):

1. Refresh news if needed.
2. Fetch candles, build a `MarketContext` for every symbol.
3. **Manage open positions first.**
4. Look for new entries in the best-scoring symbols, subject to risk limits.
5. Record equity, persist state, print a status line.

---

## 5. The strategies

| School | What it reads | What it answers |
|---|---|---|
| `htf` | Resampled higher-timeframe EMA stack + slope | Is the bigger trend up or down? Hard veto against longs in a clear downtrend. |
| `trend` | EMA 20/50/200 stack, ADX/DI, regression slope + R2, Supertrend | Is there a durable direction? |
| `momentum` | RSI, MACD histogram (ATR-scaled), ROC, stochastic, CCI | Is the move accelerating? |
| `mean_reversion` | Bollinger %B, z-score, RSI extremes, Williams %R | Has price stretched too far? Damped in trends. |
| `breakout` | Donchian 20 channel, volume confirmation, squeeze | Is price escaping a range? |
| `volume` | OBV slope, volume ratio, VWAP distance | Is real money behind the move? |
| `sentiment` | News snapshot | Is the narrative helping or hurting? |

Weights per regime are in `config.yaml` (`strategy.regime_weights`). In a range
the mean-reversion school gets 1.5x weight and trend drops to 0.45x; in a
trend it is the opposite.

A trade opens only when the **blended** score clears `strategy.entry_score`
(default 0.35). One indicator screaming is not enough.

---

## 6. How it closes trades in profit

The `TradeManager` runs on every bar for every open position, in this order:

1. **Hard stop** - `price <= stop` -> exit.
2. **Take-profit ladder** - at +1R sell 50%, at +2.5R sell 30%, at +4R close
   the rest.
3. **Breakeven** - once the trade has been +1R, move the stop to entry (+fees).
   A winner can no longer become a loser.
4. **Trailing stop** - after +1R, trail `peak - 3 x ATR` (chandelier).
5. **Profit lock** - if the trade reached +2R and gives back half of its peak R,
   close it.
6. **Signal flip** - if the ensemble score collapses below `exit_score`, leave.
   A large winner gets extra rope.
7. **Momentum decay** - MACD histogram falling three bars while RSI < 50, and
   the trade is in profit -> bank it.
8. **Time stop** - after `max_hold_bars` with less than +0.3R, free the capital.
9. **News** - shock headline or risk-off sentiment -> protect profit / exit.

Every exit is tagged with a reason, stored in the journal and shown in
`run.py status`.

---

## 7. Risk controls

All in `config.yaml` under `risk:`

| Rule | Default | Why |
|---|---|---|
| `risk_per_trade_pct` | 1.5% | Lose at most this much between entry and stop |
| `max_positions` | 3 | No concentration in one idea |
| `max_exposure_pct` | 85% | Keep a cash buffer |
| `max_position_pct` | 40% | No single coin can sink the account |
| `daily_loss_limit_pct` | 5% | Stop trading for the day when hit |
| `daily_profit_target_pct` | 0 (off) | Optional "bank the day" switch |
| `max_trades_per_day` | 30 | Anti-overtrading |
| `cooldown_minutes_after_loss` | 15 | No revenge trading |
| `atr_stop_mult` | 2.0 | Stop = 2 x ATR from entry |
| `min_edge_multiple` | 1.0 | 1R must at least cover round-trip fees + slippage |

---

## 8. News

Public RSS feeds only - no keys, no paid API. The lexicon lives in
`bot/news.py` and understands negation:

- `"SEC approves the ETF"` -> positive
- `"SEC denies the ETF approval"` -> negative

Sentiment is **one input with a capped weight**, not a crystal ball:

- `news.risk_off_threshold` (-0.40): no new longs while news is this negative.
- `news.risk_on_threshold` (0.30): mild tailwind.
- Shock words (hack, exploit, breach, bankruptcy...) close open trades that are
  not already deep underwater.

---

## 9. Backtest results

All real-data runs use MEXC klines, next-bar-open fills, 0.1% fee per side and
5 bps slippage. $100 starting balance, 40% max position.

### Real MEXC data - 15m bars, last 30 days

| Symbol | Bot | Buy & hold | Trades | Win % | Profit factor |
|---|---:|---:|---:|---:|---:|
| BTCUSDT | -5.47% | -30.06% | 27 | 30% | 0.37 |
| ETHUSDT | -2.27% | -23.56% | 30 | 43% | 0.68 |
| SOLUSDT | -2.13% | -22.26% | 30 | 47% | 0.70 |

### Real MEXC data - 60m bars, last 240 days

| Symbol | Bot | Buy & hold | Trades | Win % | Profit factor |
|---|---:|---:|---:|---:|---:|
| BTCUSDT | -5.16% | -38.72% | 25 | 40% | 0.26 |
| ETHUSDT | -2.24% | -38.82% | 30 | 37% | 0.71 |

### Real MEXC data - 4h bars, last 240 days (default timeframe)

| Symbol | Bot | Buy & hold | Trades | Win % | Profit factor |
|---|---:|---:|---:|---:|---:|
| BTCUSDT | -0.52% | -40.33% | 22 | 50% | 0.94 |
| ETHUSDT | -3.88% | -40.12% | 19 | 32% | 0.65 |
| SOLUSDT | -3.56% | -34.78% | 19 | 42% | 0.76 |
| BNBUSDT | -5.75% | -32.10% | 12 | 33% | 0.27 |

**How to read this:** the bot lost a little while the market lost a third to
40%. That is the correct behaviour for a long-only spot bot in a bear market -
capital preservation. It is not a profitable period, and no amount of tuning
changes that: you cannot make money buying spot in a market that only falls.

### Synthetic regimes - is the logic actually right?

Same code, deterministic random-walk series:

| Regime | Bot | Buy & hold | Trades | Win % | Profit factor |
|---|---:|---:|---:|---:|---:|
| Uptrend | **+13.26%** | +169.34% | 30 | 70% | 2.96 |
| Downtrend | **0.00%** | -77.88% | 0 | - | - |
| Chop | **+0.57%** | -21.84% | 13 | 54% | 1.13 |

In an uptrend it makes money with a 70% win rate. In a downtrend the
higher-timeframe veto keeps it completely out. That is exactly the design.

Run the tests yourself:

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 10. Going live - checklist

Do these in order. Do not skip.

1. **Paper trade for 2+ weeks.** Run `run-paper.bat`, watch `logs\bot.log`,
   check `run.py status`. Confirm the trades make sense to you.
2. **Create MEXC API keys** at <https://www.mexc.com/user/openapi>:
   - permission: **Spot Trading only**
   - **withdrawals: OFF** (the bot never needs them)
   - bind to your IP if you have a static one
3. **Fund the wallet.** Minimum ~$50 per position; $100-$500 to run the
   watchlist properly. Withdraw everything else from the trading account.
4. **Copy `.env.example` to `.env`** and fill in:
   ```
   MEXC_API_KEY=...
   MEXC_API_SECRET=...
   LIVE_TRADING_CONFIRM=YES
   ```
5. **Set `mode: live`** in `config.yaml` (or just use `run.py live`, which
   forces it).
6. **Start with a small size:** `risk_per_trade_pct: 0.5`, `max_positions: 1`.
7. **Launch:** `.\run-live.bat` (asks you to type `YES`), or
   `python run.py live --yes-i-understand`.

Three independent locks must line up before a real order is sent:

- `run.py live` requires `--yes-i-understand`
- `.env` must contain `LIVE_TRADING_CONFIRM=YES`
- valid API keys must be present

### Emergency stop

- Take profit: close positions manually on MEXC, then stop the bot.
- Stop the bot: close the console window or `Ctrl+C`.
- Delete `state/portfolio_live.json` only if you have flattened on the exchange
  first - the bot reconciles open positions against the exchange at startup.

---

## 11. Running 24/7

**Option A - launcher scripts (simplest)**

Double-click `run-paper.bat`. It keeps restarting the bot if it crashes.
`run-live.bat` does the same for live after a confirmation prompt.

**Option B - Windows Task Scheduler (survives logoff/reboot)**

```powershell
powershell -ExecutionPolicy Bypass -File .\install-task.ps1
# or for live:
powershell -ExecutionPolicy Bypass -File .\install-task.ps1 -Mode live
```

This registers a task named `CryptoBot` that starts at logon, restarts on
failure, and never times out.

**Option C - a VPS / always-on PC**

Run `run-paper.bat` in a `tmux`/`screen`/Windows service session. The bot is a
plain Python process with no GUI, so it runs anywhere Python runs.

**Logs:** `logs/bot.log` (rotated at 5 MB, 5 files).
**State:** `state/portfolio_<mode>.json` and `state/trades_<mode>.db`.

---

## 12. Commands

| Command | What it does |
|---|---|
| `python run.py scan` | Print news sentiment and current scores for the watchlist. No orders. |
| `python run.py paper` | Run the engine in simulation. `--cycles N` stops after N loops. |
| `python run.py backtest` | Historical simulation. `--symbols --interval --days --balance --detail` |
| `python run.py live --yes-i-understand` | Real trading. |
| `python run.py status` | Show saved portfolio, open positions, recent trades. |
| `python run.py reset` | Delete saved paper/live state and journals. |

Useful flags: `--config path.yaml`, `--log-level DEBUG`.

---

## 13. Configuration reference

Everything lives in `config.yaml`. The knobs you are most likely to touch:

| Key | Default | Meaning |
|---|---|---|
| `market.interval` | `4h` | Decision candle. `4h` had the best fee-adjusted results; `15m`/`60m` trade more often but bleed fees in a falling market. |
| `market.symbols` | 10 majors | Watchlist traded in addition to auto-scanned volume leaders. |
| `market.auto_scan` | `true` | Add top-volume USDT pairs automatically. |
| `strategy.entry_score` | `0.35` | Raise to trade less and only on strong agreement. |
| `strategy.htf_factor` | `8` | Bars aggregated into the higher-timeframe filter. |
| `risk.max_positions` | `3` | Concurrent positions. |
| `risk.risk_per_trade_pct` | `1.5` | Equity risked per trade. |
| `news.enabled` | `true` | Turn sentiment off completely if you want. |

After changing anything, re-run `run.py backtest` to see the effect before
letting it trade.

---

## 14. Project layout

```
config.yaml            configuration (the only file most users edit)
.env.example           API key template -> copy to .env
run.py                 CLI entry point
run-paper.bat          double-click 24/7 paper launcher
run-live.bat           double-click 24/7 live launcher (asks YES)
install-task.ps1       registers a Windows Scheduled Task
bot/
  config.py            config loading, defaults, validation
  models.py            Candle, MarketContext, Vote, Position, Fill, ...
  indicators.py        EMA/SMA/RSI/MACD/ATR/ADX/BB/Donchian/OBV/Supertrend...
  analysis.py          indicator bundle, regime classifier, HTF trend
  strategy/
    base.py            voting helpers
    classic.py         the strategy schools
    __init__.py        Ensemble + regime weights
  news.py              RSS collection + sentiment scoring
  risk.py              sizing, stops, targets, portfolio guard rails
  trade_manager.py     exit playbook for open positions
  portfolio.py         cash, positions, equity, stats, persistence
  journal.py           SQLite trade journal
  broker.py            PaperBroker + LiveBroker
  engine.py            the 24/7 loop
  backtest.py          event-driven backtester + reports
  exchange/
    mexc.py            signed MEXC spot REST client
    market.py          candle cache, history paging, order book
tests/test_bot.py      22 unit tests, no network needed
```

---

## 15. Limitations - what it deliberately does NOT do

- **No shorting.** Spot only. In a bear market it sits in cash. If you want to
  profit from falling prices you need MEXC futures, which is a different API,
  leverage and liquidation risk - out of scope on purpose.
- **No leverage, no margin, no futures.**
- **No high-frequency trading or arbitrage.** The edge here is patience and
  risk management, not latency.
- **No "AI reads every news source on earth".** It reads 5 public RSS feeds and
  scores them with a transparent lexicon. That is honest and debuggable.
- **No guarantee of profit.** See section 1.

---

## 16. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `SIZE ... below exchange minimum` | Wallet too small for MEXC's 1 USDT minimum. Fund the account or lower `max_positions`. |
| `SIZE ... edge too thin` | Stop distance is smaller than round-trip costs. Normal on quiet 1m/5m charts - the bot is protecting you from fee bleed. |
| `entries blocked: cooling off after loss` | Cooldown is working. Wait `cooldown_minutes_after_loss`. |
| `live trading is locked` | `.env` is missing `LIVE_TRADING_CONFIRM=YES`. |
| `Invalid interval` | MEXC uses `60m`, not `1h`. The client maps it for you. |
| News feed errors in DEBUG | A feed is down or blocking; the bot carries on with the others. |
| `exchange error: code=700003` | Clock skew. The client resyncs automatically on this code. |

---

## 17. Disclaimer

This software is provided for educational purposes. It is not financial advice.
Cryptocurrency trading involves substantial risk of loss. Past performance and
backtest results do not guarantee future results. Only trade with money you can
afford to lose entirely. You are responsible for every order the bot sends from
your account.
# Crypto-Bot
