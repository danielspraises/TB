@echo off
REM Starts the bot and opens the dashboard. MetaTrader 5 must be open and logged in first.
REM Emergency stop: use the button on the dashboard, or create an empty file named KILL here.
cd /d "%~dp0"
if not exist config.toml (
    echo No config.toml yet. Run setup.bat first.
    pause
    exit /b 1
)
start "TB dashboard" cmd /c start_dashboard.bat
call .venv\Scripts\activate.bat
python scripts\run_bot.py
pause
