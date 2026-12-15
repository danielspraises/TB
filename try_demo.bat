@echo off
REM Tries the whole bot and dashboard with a PRETEND market. No MetaTrader 5 needed.
REM Nothing here touches your real settings or any broker account.
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
    echo Not installed yet. Run setup.bat first.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python scripts\run_demo.py
pause
