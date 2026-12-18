@echo off
setlocal
cd /d "%~dp0"
title Crypto Bot - LIVE MODE

echo ============================================================
echo   LIVE MODE - THIS SENDS REAL ORDERS WITH REAL MONEY
echo ============================================================
echo.
echo Before continuing, make sure:
echo   1. .env contains MEXC_API_KEY and MEXC_API_SECRET
echo   2. .env contains LIVE_TRADING_CONFIRM=YES
echo   3. The API key has SPOT TRADING only, withdrawals DISABLED
echo   4. You have paper traded this exact config for at least 2 weeks
echo   5. You can afford to lose the whole balance
echo.
set /p CONFIRM=Type YES to continue: 
if /I not "%CONFIRM%"=="YES" (
    echo Cancelled.
    pause
    exit /b 1
)

set PY=.venv\Scripts\python.exe
if not exist "%PY%" (
    echo Run run-paper.bat once first to install everything.
    pause
    exit /b 1
)

:loop
"%PY%" run.py live --yes-i-understand
echo.
echo [watchdog] Bot stopped. Restarting in 30s. Press Ctrl+C to abort.
timeout /t 30 /nobreak >nul
goto loop
