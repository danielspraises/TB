"""Telegram gateway for many users: alerts, per-account commands and natural-language chat.

Identity: a Telegram chat is only recognised after the owner of an account generates a one-time
code in the web app and sends `/link CODE` from that chat. Messages from any chat that is not
linked (and is not presenting a code) are dropped silently.

Scope: every command acts only on the sender's OWN account. `/kill` (close everything for everyone and
latch the whole system) is reserved for superadmins. Chat goes to Claude with read-only tools bound
to the sender's own data; nothing typed here can open a trade.

All behaviour lives in `handle_text` (library independent, unit tested). `python-telegram-bot` is
imported lazily in `start()` only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Protocol

from accounts.repo import AccountsRepo
from accounts.security import hash_token
from storage.db import Database

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 3900  # Telegram hard limit is 4096
LINK_ATTEMPTS_PER_HOUR = 5

HELP_USER = (
    "Commands:\n"
    "/status - balance, equity, daily PnL, open trades, state\n"
    "/pause - stop opening new trades on your account (SL/TP stay active)\n"
    "/resume - resume (unless auto-paused or locked)\n"
    "/flatten - close all your open trades now\n"
    "/unlink - disconnect this chat from your account\n"
    "Anything else you type is answered by Claude (read-only, your account only)."
)
HELP_ADMIN = HELP_USER + "\n/kill - SYSTEM kill-switch: close every account's trades and lock the system"
HELP_UNLINKED = "This chat is not linked to an account. Generate a code in the web app (Settings > Telegram) and send /link CODE."


class BotController(Protocol):
    async def status_text(self, user_id: int) -> str: ...
    async def pause_user(self, user_id: int) -> str: ...
    async def resume_user(self, user_id: int) -> str: ...
    async def flatten_user(self, user_id: int, reason: str = ...) -> str: ...
    async def kill_all(self, reason: str) -> str: ...
    async def chat(self, user_id: int, text: str, history: list[dict]) -> str: ...


def clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class TelegramGateway:
    def __init__(self, token: str, controller: BotController, repo: AccountsRepo, db: Database) -> None:
        self._token = token
        self.controller, self.repo, self.db = controller, repo, db
        self._app = None
        self._link_failures: dict[int, deque[float]] = defaultdict(deque)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def parse_command(text: str) -> tuple[str | None, str]:
        text = text.strip()
        if not text.startswith("/"):
            return None, text
        head, _, rest = text.partition(" ")
        return head[1:].split("@")[0].lower(), rest.strip()

    def _link_rate_limited(self, chat_id: int) -> bool:
        q, now = self._link_failures[chat_id], time.monotonic()
        while q and now - q[0] > 3600:
            q.popleft()
        return len(q) >= LINK_ATTEMPTS_PER_HOUR

    async def _link(self, chat_id: int, code: str) -> str:
        if self._link_rate_limited(chat_id):
            return "Too many attempts. Try again in an hour."
        user_id = await asyncio.to_thread(self.repo.consume_link_code, hash_token(code.strip().upper()))
        user = await asyncio.to_thread(self.repo.get_user, user_id) if user_id else None
        if not user or user["status"] != "active":
            self._link_failures[chat_id].append(time.monotonic())
            return "That code is invalid or has expired. Generate a new one in the web app."
        await asyncio.to_thread(self.repo.set_telegram, user["id"], chat_id)
        await asyncio.to_thread(self.repo.add_audit, user["id"], "telegram_linked", "")
        return f"Linked to {user['email']}. Send /help to see what you can do."

    # ------------------------------------------------------------------ main entry
    async def handle_text(self, chat_id: int | None, text: str) -> str | None:
        """Return the reply, or None to stay silent."""
        text = (text or "").strip()
        if chat_id is None or not text:
            return None
        cmd, arg = self.parse_command(text)
        user = await asyncio.to_thread(self.repo.get_user_by_telegram, chat_id)

        if user is None or user["status"] != "active":
            if cmd == "link" and arg:
                return await self._link(chat_id, arg)
            if cmd in ("start", "help"):
                return HELP_UNLINKED
            log.warning("ignored Telegram message from unlinked chat %s", chat_id)
            return None

        uid, is_admin = user["id"], user["role"] == "superadmin"
        try:
            if cmd in ("start", "help"):
                return HELP_ADMIN if is_admin else HELP_USER
            if cmd == "status":
                return clip(await self.controller.status_text(uid))
            if cmd == "pause":
                return await self.controller.pause_user(uid)
            if cmd == "resume":
                return await self.controller.resume_user(uid)
            if cmd == "flatten":
                return clip(await self.controller.flatten_user(uid))
            if cmd == "unlink":
                await asyncio.to_thread(self.repo.set_telegram, uid, None)
                return "Unlinked. This chat will no longer receive alerts."
            if cmd == "link":
                return "This chat is already linked."
            if cmd == "kill":
                if not is_admin:
                    return "Only an administrator can use /kill. Use /flatten to close your own trades."
                await asyncio.to_thread(self.repo.add_audit, uid, "system_kill", "via Telegram")
                return clip(await self.controller.kill_all(f"manual /kill from Telegram by {user['email']}"))
            if cmd is not None:
                return f"Unknown command /{cmd}.\n\n{HELP_ADMIN if is_admin else HELP_USER}"
            return clip(await self._chat(uid, text))
        except Exception:  # noqa: BLE001
            log.exception("Telegram handler failed for %r", text[:40])
            return "Something went wrong handling that. Check the logs; /status may still work."

    async def _chat(self, user_id: int, text: str) -> str:
        history = await self.db.recent_chat(user_id, 10)
        await self.db.add_chat(user_id, "user", text)
        reply = await self.controller.chat(user_id, text, history)
        await self.db.add_chat(user_id, "assistant", reply)
        return reply

    # ------------------------------------------------------------------ outbound (Notifier)
    async def _send(self, chat_id: int, text: str) -> None:
        if self._app is None:
            log.info("ALERT (telegram not started) chat=%s: %s", chat_id, text)
            return
        try:
            await self._app.bot.send_message(chat_id=chat_id, text=clip(text))
        except Exception:  # noqa: BLE001 - alerting must never break trading
            log.exception("failed to send Telegram message")

    async def to_user(self, user_id: int, text: str) -> None:
        user = await asyncio.to_thread(self.repo.get_user, user_id)
        if user and user.get("telegram_chat_id"):
            await self._send(int(user["telegram_chat_id"]), text)
        else:
            log.info("ALERT user=%s (no Telegram linked): %s", user_id, text)

    async def to_admins(self, text: str) -> None:
        chat_ids = await asyncio.to_thread(self.repo.list_admin_chat_ids)
        if not chat_ids:
            log.info("ALERT admins (no Telegram linked): %s", text)
        for cid in chat_ids:
            await self._send(cid, text)

    # ------------------------------------------------------------------ library wiring
    async def start(self) -> None:
        from telegram import Update  # noqa: F401
        from telegram.ext import Application, ContextTypes, MessageHandler, filters

        async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            msg, chat = update.effective_message, update.effective_chat
            if msg is None or msg.text is None or chat is None or chat.type != "private":
                return  # private chats only: never answer in groups
            reply = await self.handle_text(chat.id, msg.text)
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
