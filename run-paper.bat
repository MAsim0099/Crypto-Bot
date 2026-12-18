@echo off
setlocal
cd /d "%~dp0"
title Crypto Bot - PAPER MODE
set PY=.venv\Scripts\python.exe

if not exist "%PY%" (
    echo [setup] Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 goto :nopython
    "%PY%" -m pip install --upgrade pip
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 goto :nopython
)

if not exist ".env" (
    if exist ".env.example" copy ".env.example" ".env" >nul
    echo [setup] Created .env from .env.example
)

:loop
echo.
echo ============================================================
echo   PAPER MODE - simulated fills, real market data
echo   No real money is used. Press Ctrl+C to stop.
echo ============================================================
"%PY%" run.py paper
echo.
echo [watchdog] Bot stopped (exit code %ERRORLEVEL%). Restarting in 10s...
timeout /t 10 /nobreak >nul
goto loop

:nopython
echo.
echo Python was not found. Install Python 3.10+ from python.org,
echo then run this file again.
pause
