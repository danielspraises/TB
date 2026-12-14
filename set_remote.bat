@echo off
REM Lets you open the dashboard from your phone or another laptop (through Tailscale).
REM Run this once after installing Tailscale on this computer and on your phone.
REM To switch it off again, run:  set_remote.bat --off
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (
    echo Not installed yet. Run setup.bat first.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python scripts\setup_remote.py %*
pause
