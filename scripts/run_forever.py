"""Runs the bot under a supervisor: if it crashes it is restarted automatically.
Used by install_autostart.bat so the bot survives crashes and server reboots.
A clean stop (Emergency stop button) is respected and not restarted."""

import sys

from tb.supervisor import supervise

if __name__ == "__main__":
    sys.exit(supervise([sys.executable, "scripts/run_bot.py"], name="the bot"))
