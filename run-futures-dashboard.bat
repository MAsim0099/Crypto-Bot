@echo off
REM MEXC USDT-M futures dashboard - http://127.0.0.1:8080
REM Set DASHBOARD_PASSWORD before exposing it beyond localhost.
cd /d "%~dp0"
python run_futures.py dashboard %*
pause
