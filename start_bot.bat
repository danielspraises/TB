@echo off
REM Starts the bot. MetaTrader 5 must be open and logged in first.
REM To stop the bot safely: create an empty file named KILL in this folder.
cd /d "%~dp0"
if not exist config.toml (
    echo No config.toml yet. Run setup.bat first.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python scripts\run_bot.py
pause
