@echo off
REM Run ONCE on the Windows VPS (after setup.bat and a successful test run).
REM Makes the bot and the dashboard start by themselves every time the server
REM starts or you sign in, and restarts the bot if it crashes.
REM To undo:  install_autostart.bat --remove
cd /d "%~dp0"
if /i "%1"=="--remove" (
    schtasks /Delete /TN "TB bot" /F
    schtasks /Delete /TN "TB dashboard" /F
    echo Removed.
    pause
    exit /b 0
)
if not exist .venv\Scripts\python.exe (
    echo Not installed yet. Run setup.bat first.
    pause
    exit /b 1
)
if not exist config.toml (
    echo No config.toml yet. Run setup.bat first.
    pause
    exit /b 1
)
REM The 1-minute delay gives MetaTrader 5 time to open and log in first.
schtasks /Create /TN "TB bot" /SC ONLOGON /DELAY 0001:00 /RL HIGHEST /F ^
  /TR "cmd /c cd /d \"%~dp0\" && .venv\Scripts\python.exe scripts\run_forever.py"
schtasks /Create /TN "TB dashboard" /SC ONLOGON /DELAY 0000:30 /RL HIGHEST /F ^
  /TR "cmd /c cd /d \"%~dp0\" && .venv\Scripts\python.exe scripts\run_dashboard.py --no-browser"
echo.
echo Done. Next: make MetaTrader 5 start at sign-in and set the server to sign in
echo automatically after a restart. See docs\VPS_SETUP.md, steps 6 and 7.
pause
