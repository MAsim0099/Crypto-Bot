"""Crypto trading bot for MEXC (spot).

Package layout
--------------
config      configuration loading and validation
models      core data structures
indicators  technical analysis, pure Python
analysis    turns raw candles into a MarketContext (indicators + regime)
strategy    the trading schools and the ensemble that blends them
news        RSS news collection and sentiment scoring
risk        position sizing and portfolio-level guard rails
portfolio   cash / positions / equity book keeping
journal     SQLite trade log
broker      paper broker and live MEXC broker
trade_manager  the "trader brain" that manages and closes open positions
engine      the 24/7 loop
backtest    event driven backtester
"""

__version__ = "1.0.0"
