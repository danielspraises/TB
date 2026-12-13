@echo off
REM Opens the dashboard in your browser. Stopping it does not stop the bot.
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
    echo Not installed yet. Run setup.bat first.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python scripts\run_dashboard.py
pause
