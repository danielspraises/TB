"""Optional Telegram alerts. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."""

from __future__ import annotations

import logging
import os
import urllib.parse
import urllib.request
from typing import Callable

log = logging.getLogger("tb.alerts")


def telegram_alert() -> Callable[[str], None]:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return lambda msg: log.info("ALERT: %s", msg)

    def send(msg: str) -> None:
        log.info("ALERT: %s", msg)
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10
            )
        except Exception:  # alerts must never crash the bot
            log.exception("telegram alert failed")

    return send
