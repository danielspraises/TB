"""Run the live bot (Windows, MT5 terminal running and logged in).

  python scripts/run_bot.py

Starts in dry-run mode unless config.toml sets dry_run = false. Create a file
named KILL in the working directory to flatten everything and stop the bot.
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from tb.alerts import telegram_alert
from tb.bot import Bot
from tb.broker.mt5 import MT5Broker
from tb.config import ConfigError, load_settings
from tb.risk import RiskManager


def setup_logging() -> None:
    Path("logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler("logs/bot.log", maxBytes=5_000_000, backupCount=5)
    console = logging.StreamHandler()
    for h in (file_handler, console):
        h.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, console])


def main() -> None:
    if not Path("config.toml").exists():
        sys.exit("config.toml not found: copy config.example.toml and edit it.")
    setup_logging()
    try:
        st = load_settings("config.toml")
    except ConfigError as exc:
        sys.exit(f"Settings problem: {exc}")

    broker = MT5Broker(magic=st.magic, allow_live=st.allow_live)
    broker.connect()
    try:
        risk = RiskManager(st.risk, broker.account().equity)
        logging.getLogger("tb").info("Mode: %s | dry_run: %s", st.mode, st.bot.dry_run)
        bot = Bot(broker, st.build_strategy(), risk, st.bot, alert=telegram_alert())
        bot.run_forever()
    finally:
        broker.shutdown()


if __name__ == "__main__":
    main()
