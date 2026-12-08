@echo off
REM One-time setup on Windows: installs the bot and asks you the setup questions.
REM Needs Python 3.11+ installed ("Add Python to PATH" ticked during install).
cd /d "%~dp0"
if not exist .venv (
    python -m venv .venv || goto :fail
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -e ".[mt5]" || goto :fail
python scripts\setup_wizard.py
pause
exit /b 0
:fail
echo Setup failed. Is Python 3.11 or newer installed and on PATH?
pause
exit /b 1
