"""Checks that this computer is ready: python, settings, MetaTrader 5, pairs, algo trading.

  python scripts/check_setup.py        (or double-click check_setup.bat)

Run this BEFORE start_bot.bat. It tells you in plain words what to fix.
"""

import sys

from tb.doctor import render, run_checks

if __name__ == "__main__":
    checks = run_checks()
    print("\nChecking your setup...\n")
    print(render(checks))
    sys.exit(0 if all(c.ok for c in checks) else 1)
