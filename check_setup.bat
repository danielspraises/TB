@echo off
REM Checks everything needed before the bot can run. Open MetaTrader 5 and log in to a DEMO account first.
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
    echo Not installed yet. Run setup.bat first.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python scripts\check_setup.py
pause
