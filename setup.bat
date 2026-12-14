@echo off
REM One-time setup on Windows: installs the bot and asks you the setup questions.
REM Needs Python 3.11+ installed ("Add Python to PATH" ticked during install).
cd /d "%~dp0"
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" || goto :oldpython
if not exist .venv (
    python -m venv .venv || goto :fail
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -e ".[mt5]" || goto :fail
python scripts\setup_wizard.py
pause
exit /b 0
:oldpython
echo Python 3.11 or newer is required. Install it from python.org (tick "Add Python to PATH"), then run this again.
pause
exit /b 1
:fail
echo Setup failed. Is Python 3.11 or newer installed and on PATH?
pause
exit /b 1
