"""Telegram gateway: alerts, emergency commands and natural-language chat.

Security: only TELEGRAM_ALLOWED_USER_ID is served. Messages from anyone else are dropped
silently (no reply, so the bot does not even confirm it exists) and logged.

All behaviour lives in `TelegramGateway.handle_text`, which is library-independent and unit
tested. `python-telegram-bot` is imported lazily in `start()` only.

Chat goes to Claude with READ-ONLY tools; nothing typed here can reach the broker except the
explicit slash commands below, and none of those can open a trade.
"""

from __future__ import annotations

import logging
from typing import Protocol

from storage.db import Database

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 3900  # Telegram hard limit is 4096

HELP_TEXT = (
    "Commands:\n"
    "/status - balance, equity, daily PnL, open trades, bot state\n"
    "/pause - stop opening new trades (SL/TP stay active)\n"
    "/resume - resume trading (unless auto-paused or killed)\n"
    "/flatten - close all open trades now\n"
    "/kill - close everything and lock the bot until manual restart\n"
    "Anything else you type is answered by Claude (read-only)."
)


class BotController(Protocol):
    async def status_text(self) -> str: ...
    async def pause(self) -> str: ...
    async def resume(self) -> str: ...
    async def flatten(self) -> str: ...
    async def kill(self, reason: str) -> str: ...
    async def chat(self, text: str, history: list[dict]) -> str: ...


def clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class TelegramGateway:
    def __init__(self, token: str, allowed_user_id: int, controller: BotController, db: Database) -> None:
        self._token = token
        self.allowed_user_id = int(allowed_user_id)
        self.controller = controller
        self.db = db
        self._app = None

    # ------------------------------------------------------------------ pure logic
    def is_authorized(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) == self.allowed_user_id

    @staticmethod
    def parse_command(text: str) -> str | None:
        text = text.strip()
        if not text.startswith("/"):
            return None
        return text.split()[0][1:].split("@")[0].lower()

    async def handle_text(self, user_id: int | None, text: str) -> str | None:
        """Return the reply, or None to stay silent (unauthorised sender or empty message)."""
        if not self.is_authorized(user_id):
            log.warning("ignored Telegram message from unauthorised user id %s", user_id)
            return None
        text = (text or "").strip()
        if not text:
            return None

        cmd = self.parse_command(text)
        try:
            if cmd in ("start", "help"):
                return HELP_TEXT
            if cmd == "status":
                return clip(await self.controller.status_text())
            if cmd == "pause":
                return await self.controller.pause()
            if cmd == "resume":
                return await self.controller.resume()
            if cmd == "flatten":
                return clip(await self.controller.flatten())
            if cmd == "kill":
                return clip(await self.controller.kill("manual /kill from Telegram"))
            if cmd is not None:
                return f"Unknown command /{cmd}.\n\n{HELP_TEXT}"
            return clip(await self._chat(user_id, text))
        except Exception:  # noqa: BLE001
            log.exception("Telegram handler failed for %r", text[:40])
            return "Something went wrong handling that. Check the logs; /status may still work."

    async def _chat(self, user_id: int, text: str) -> str:
        history = await self.db.recent_chat(user_id, 10)
        await self.db.add_chat(user_id, "user", text)
        reply = await self.controller.chat(text, history)
        await self.db.add_chat(user_id, "assistant", reply)
        return reply

    # ------------------------------------------------------------------ outbound
    async def send_alert(self, text: str) -> None:
        """Push a message to the owner. Never raises: alerting must not break trading."""
        if self._app is None:
            log.info("ALERT (telegram not started): %s", text)
            return
        try:
            await self._app.bot.send_message(chat_id=self.allowed_user_id, text=clip(text))
        except Exception:  # noqa: BLE001
            log.exception("failed to send Telegram alert")

    # ------------------------------------------------------------------ library wiring
    async def start(self) -> None:
        from telegram import Update  # noqa: F401  (lazy: keeps tests independent of the library)
        from telegram.ext import Application, ContextTypes, MessageHandler, filters

        async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            msg = update.effective_message
            user = update.effective_user
            if msg is None or msg.text is None:
                return
            reply = await self.handle_text(user.id if user else None, msg.text)
            if reply:
                await msg.reply_text(reply)

        app = Application.builder().token(self._token).build()
        app.add_handler(MessageHandler(filters.TEXT, on_message))
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        self._app = app
        log.info("Telegram bot started")

    async def stop(self) -> None:
        app, self._app = self._app, None
        if app is None:
            return
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("error while stopping Telegram bot")
