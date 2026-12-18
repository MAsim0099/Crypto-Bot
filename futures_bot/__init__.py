"""Autonomous MEXC USDT-M futures trading system.

The package is intentionally separate from the spot bot in ``bot/``.  It reuses
the proven indicator and news-lexicon code, but every futures-specific concern
(contracts, leverage, isolated margin, liquidation, SHORT execution, funding,
order reconciliation) lives here.

Nothing in this package places an order unless:
  * mode == "live",
  * MEXC_API_KEY / MEXC_API_SECRET are present,
  * LIVE_TRADING_CONFIRM == "YES",
  * the CLI is started with --yes-i-understand,
  * the control file is not in kill/pause state.
"""

__version__ = "1.0.0"
