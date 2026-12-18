@echo off
REM MEXC USDT-M futures bot - REAL MONEY trading.
REM This launcher still requires you to type YES, and .env must contain
REM LIVE_TRADING_CONFIRM=YES plus futures read+trade API keys (no withdrawal).
cd /d "%~dp0"
echo.
echo ============================================================
echo  LIVE TRADING - REAL ORDERS - REAL LOSSES POSSIBLE
echo  Keys must be futures read + trade only. Withdrawal must be OFF.
echo  The bot confirms every fill by externalOid and never blind-retries.
echo ============================================================
echo.
set "CONFIRM="
set /p CONFIRM=Type YES to start live trading: 
if /I not "%CONFIRM%"=="YES" (
  echo Cancelled. Nothing was started.
  pause
  exit /b 2
)
python run_futures.py live --yes-i-understand %*
pause
