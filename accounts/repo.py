"""Synchronous repository for accounts: users, sessions, broker credentials, settings.

Every call opens its own short-lived connection (WAL mode makes this safe next to the async
trading `Database`). All SQL is parameterised. Broker tokens are only ever handled here in
their ENCRYPTED form; decryption happens in the orchestrator through `TokenVault`.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

from accounts.settings_models import SystemSettings, UserSettings
from storage.db import iso, open_connection

PUBLIC_USER_FIELDS = "id, email, display_name, role, status, telegram_chat_id, created_at, last_login_at"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


class AccountsRepo:
    def __init__(self, path: str) -> None:
        self.path = path
        self._keepalive = open_connection(path) if path == ":memory:" else None  # tests only
        if self._keepalive is None:
            open_connection(path).close()  # ensure the schema exists

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._keepalive or open_connection(self.path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if self._keepalive is None:
                conn.close()

    # ------------------------------------------------------------------ users
    def create_user(self, email: str, display_name: str, role: str, invite_hash: str | None, invite_expires: datetime | None, password_hash: str | None = None, status: str = "invited") -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO users (email, display_name, role, status, password_hash, invite_hash, invite_expires_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (email, display_name, role, status, password_hash, invite_hash, iso(invite_expires), iso(_now())),
            )
            return int(cur.lastrowid)

    def get_user(self, user_id: int, include_secret: bool = False) -> dict | None:
        cols = "*" if include_secret else PUBLIC_USER_FIELDS
        with self._conn() as c:
            return _row(c.execute(f"SELECT {cols} FROM users WHERE id=?", (user_id,)).fetchone())

    def get_user_by_email(self, email: str, include_secret: bool = False) -> dict | None:
        cols = "*" if include_secret else PUBLIC_USER_FIELDS
        with self._conn() as c:
            return _row(c.execute(f"SELECT {cols} FROM users WHERE email=?", (email,)).fetchone())

    def list_users(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(f"SELECT {PUBLIC_USER_FIELDS} FROM users ORDER BY id")]

    def count_superadmins(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND status='active'").fetchone()[0])

    def set_status(self, user_id: int, status: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))

    def set_role(self, user_id: int, role: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))

    def set_password(self, user_id: int, password_hash: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET password_hash=?, status=CASE WHEN status='invited' THEN 'active' ELSE status END, invite_hash=NULL, invite_expires_at=NULL WHERE id=?", (password_hash, user_id))

    def set_invite(self, user_id: int, invite_hash: str, expires: datetime) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET invite_hash=?, invite_expires_at=?, status=CASE WHEN password_hash IS NULL THEN 'invited' ELSE status END WHERE id=?", (invite_hash, iso(expires), user_id))

    def find_user_by_invite(self, invite_hash: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT id, email, display_name, role, status, invite_expires_at FROM users WHERE invite_hash=?", (invite_hash,)).fetchone()
        if row is None:
            return None
        if datetime.fromisoformat(row["invite_expires_at"]) < _now():
            return None
        return dict(row)

    def touch_login(self, user_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET last_login_at=? WHERE id=?", (iso(_now()), user_id))

    # ------------------------------------------------------------------ sessions
    def create_session(self, user_id: int, token_hash: str, csrf: str, ttl: timedelta) -> None:
        now = _now()
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (iso(now),))
            c.execute("INSERT INTO sessions (token_hash, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)", (token_hash, user_id, csrf, iso(now), iso(now + ttl)))

    def get_session(self, token_hash: str) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT s.csrf, s.expires_at, u.id AS user_id, u.email, u.display_name, u.role, u.status, u.telegram_chat_id "
                "FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=?",
                (token_hash,),
            ).fetchone()
        if row is None or datetime.fromisoformat(row["expires_at"]) < _now() or row["status"] != "active":
            return None
        return dict(row)

    def delete_session(self, token_hash: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def delete_user_sessions(self, user_id: int, keep: str | None = None) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash IS NOT ?", (user_id, keep))

    # ------------------------------------------------------------------ broker accounts
    def upsert_broker(self, user_id: int, env: str, oanda_account_id: str, token_enc: str, currency: str | None, broker: str = "oanda") -> None:
        """`oanda_account_id` is the broker's account id for any broker (column name kept from v1)."""
        with self._conn() as c:
            c.execute(
                "INSERT INTO broker_accounts (user_id, env, oanda_account_id, token_enc, currency, status, last_error, updated_at, broker) VALUES (?,?,?,?,?, 'ok', NULL, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET env=excluded.env, oanda_account_id=excluded.oanda_account_id, token_enc=excluded.token_enc, currency=excluded.currency, status='ok', last_error=NULL, updated_at=excluded.updated_at, broker=excluded.broker",
                (user_id, env, oanda_account_id, token_enc, currency, iso(_now()), broker),
            )

    def update_broker_secret(self, user_id: int, token_enc: str) -> None:
        """Store refreshed credentials. Deliberately leaves updated_at alone so the live connection isn't rebuilt."""
        with self._conn() as c:
            c.execute("UPDATE broker_accounts SET token_enc=? WHERE user_id=?", (token_enc, user_id))

    def get_broker(self, user_id: int, include_token: bool = False) -> dict | None:
        cols = "*" if include_token else "user_id, broker, env, oanda_account_id, currency, status, last_error, updated_at"
        with self._conn() as c:
            return _row(c.execute(f"SELECT {cols} FROM broker_accounts WHERE user_id=?", (user_id,)).fetchone())

    def delete_broker(self, user_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM broker_accounts WHERE user_id=?", (user_id,))

    def set_broker_status(self, user_id: int, status: str, error: str | None = None) -> None:
        with self._conn() as c:
            c.execute("UPDATE broker_accounts SET status=?, last_error=? WHERE user_id=?", (status, (error or "")[:300] or None, user_id))

    def list_tradable_users(self) -> list[dict]:
        """Active users with a connected broker. Includes the encrypted token for the orchestrator."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT u.id AS user_id, u.email, u.display_name, u.role, u.telegram_chat_id, b.broker, b.env, b.oanda_account_id, b.token_enc, b.currency, b.status, b.updated_at AS broker_updated_at "
                "FROM users u JOIN broker_accounts b ON b.user_id = u.id WHERE u.status='active' ORDER BY u.id"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ settings
    def get_system_settings(self) -> SystemSettings:
        with self._conn() as c:
            row = c.execute("SELECT value FROM system_settings WHERE key='system'").fetchone()
        if row is None:
            return SystemSettings()
        try:
            return SystemSettings.model_validate(json.loads(row["value"]))
        except Exception:  # noqa: BLE001 - a corrupt row must never loosen limits: fall back to safe defaults
            return SystemSettings()

    def set_system_settings(self, settings: SystemSettings) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO system_settings (key, value, updated_at) VALUES ('system', ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (settings.model_dump_json(), iso(_now())),
            )

    def get_user_settings(self, user_id: int) -> UserSettings:
        with self._conn() as c:
            row = c.execute("SELECT value FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            return UserSettings()
        try:
            return UserSettings.model_validate(json.loads(row["value"]))
        except Exception:  # noqa: BLE001
            return UserSettings()

    def set_user_settings(self, user_id: int, settings: UserSettings) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO user_settings (user_id, value, updated_at) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (user_id, settings.model_dump_json(), iso(_now())),
            )

    # ------------------------------------------------------------------ telegram linking
    def create_link_code(self, user_id: int, code_hash: str, ttl: timedelta) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM link_codes WHERE user_id=? OR expires_at < ?", (user_id, iso(_now())))
            c.execute("INSERT INTO link_codes (code_hash, user_id, expires_at) VALUES (?,?,?)", (code_hash, user_id, iso(_now() + ttl)))

    def consume_link_code(self, code_hash: str) -> int | None:
        """Single use: returns the user id and deletes the code, or None if unknown/expired."""
        with self._conn() as c:
            row = c.execute("SELECT user_id, expires_at FROM link_codes WHERE code_hash=?", (code_hash,)).fetchone()
            if row is None:
                return None
            c.execute("DELETE FROM link_codes WHERE code_hash=?", (code_hash,))
            if datetime.fromisoformat(row["expires_at"]) < _now():
                return None
            return int(row["user_id"])

    def set_telegram(self, user_id: int, chat_id: int | None) -> None:
        with self._conn() as c:
            if chat_id is not None:
                c.execute("UPDATE users SET telegram_chat_id=NULL WHERE telegram_chat_id=?", (chat_id,))  # a chat belongs to one user
            c.execute("UPDATE users SET telegram_chat_id=? WHERE id=?", (chat_id, user_id))

    def get_user_by_telegram(self, chat_id: int) -> dict | None:
        with self._conn() as c:
            return _row(c.execute(f"SELECT {PUBLIC_USER_FIELDS} FROM users WHERE telegram_chat_id=?", (chat_id,)).fetchone())

    def list_admin_chat_ids(self) -> list[int]:
        with self._conn() as c:
            return [int(r[0]) for r in c.execute("SELECT telegram_chat_id FROM users WHERE role='superadmin' AND status='active' AND telegram_chat_id IS NOT NULL")]

    def count_open_trades(self, user_id: int) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND status='OPEN'", (user_id,)).fetchone()[0])

    # ------------------------------------------------------------------ admin audit
    def add_audit(self, actor_id: int | None, action: str, detail: str = "") -> None:
        with self._conn() as c:
            c.execute("INSERT INTO admin_audit (ts, actor_id, action, detail) VALUES (?,?,?,?)", (iso(_now()), actor_id, action, detail[:500]))

    def list_audit(self, limit: int = 50) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT a.ts, a.action, a.detail, u.email AS actor FROM admin_audit a LEFT JOIN users u ON u.id = a.actor_id ORDER BY a.id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
