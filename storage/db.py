"""SQLite persistence (WAL mode), multi-user.

* `Database` is the async repository used by the trading side. Every trade / equity / chat row
  belongs to a user; `Database.for_user(id)` returns a `UserDb` bound to one user so per-user code
  (reconciler, tools, control state) cannot touch another user's rows by accident.
* The same schema is used by the synchronous accounts repo (`accounts/repo.py`) for users,
  sessions, broker credentials and settings.
* stdlib `sqlite3` runs in a worker thread behind a lock, so the event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('superadmin','user')),
    status TEXT NOT NULL DEFAULT 'invited' CHECK (status IN ('invited','active','disabled')),
    password_hash TEXT,
    invite_hash TEXT, invite_expires_at TEXT,
    telegram_chat_id INTEGER,
    created_at TEXT NOT NULL, last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_telegram ON users(telegram_chat_id) WHERE telegram_chat_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_accounts (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    env TEXT NOT NULL CHECK (env IN ('practice','live')),
    oanda_account_id TEXT NOT NULL,
    token_enc TEXT NOT NULL,
    currency TEXT,
    status TEXT NOT NULL DEFAULT 'ok', last_error TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS user_settings (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS link_codes (
    code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor_id INTEGER, action TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS candles (
    instrument TEXT NOT NULL, timeframe TEXT NOT NULL, time TEXT NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL,
    PRIMARY KEY (instrument, timeframe, time)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    broker_trade_id TEXT,
    client_order_id TEXT,
    instrument TEXT NOT NULL, side TEXT NOT NULL, units REAL NOT NULL,
    entry_price REAL, stop_loss REAL, take_profit REAL,
    opened_at TEXT, closed_at TEXT, close_price REAL, realized_pnl REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    thesis TEXT, invalidation TEXT, confidence REAL, audit_id INTEGER,
    close_reason TEXT, source TEXT DEFAULT 'agent',
    UNIQUE (user_id, broker_trade_id), UNIQUE (user_id, client_order_id)
);
CREATE INDEX IF NOT EXISTS idx_trades_user_status ON trades(user_id, status);
CREATE TABLE IF NOT EXISTS claude_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, kind TEXT NOT NULL, user_id INTEGER, instrument TEXT, model TEXT,
    prompt_hash TEXT, inputs TEXT, tool_calls TEXT, decision TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id INTEGER NOT NULL, user_id INTEGER NOT NULL, ts TEXT NOT NULL,
    approved INTEGER NOT NULL, executed INTEGER NOT NULL DEFAULT 0,
    verdict TEXT, error TEXT,
    UNIQUE (audit_id, user_id)
);
CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, user_id INTEGER, role TEXT NOT NULL, content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS equity_log (
    user_id INTEGER NOT NULL, ts TEXT NOT NULL, equity REAL NOT NULL, balance REAL,
    PRIMARY KEY (user_id, ts)
);
"""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _json(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, default=str)


def open_connection(path: str) -> sqlite3.Connection:
    """Configured connection (WAL, foreign keys, busy timeout, schema ensured)."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Small forward-only migrations for databases created by earlier versions."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(broker_accounts)")}
    if "broker" not in cols:
        # `oanda_account_id` now holds the broker's account id whatever the broker is (kept to avoid a table rebuild)
        conn.execute("ALTER TABLE broker_accounts ADD COLUMN broker TEXT NOT NULL DEFAULT 'oanda'")


class Database:
    def __init__(self, path: str = "data/fx_agent.db") -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:
        self._conn = await asyncio.to_thread(open_connection, self.path)

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                if self._conn:
                    self._conn.close()
                    self._conn = None

        await asyncio.to_thread(_close)

    def for_user(self, user_id: int) -> "UserDb":
        return UserDb(self, user_id)

    # ------------------------------------------------------------------ primitives
    def _run(self, sql: str, params: tuple, fetch: bool):
        assert self._conn is not None, "Database.connect() was not called"
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()] if fetch else cur.lastrowid
            self._conn.commit()
            return rows

    async def execute(self, sql: str, params: tuple = ()) -> int:
        return await asyncio.to_thread(self._run, sql, params, False)

    async def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return await asyncio.to_thread(self._run, sql, params, True)

    # ------------------------------------------------------------------ candles
    async def upsert_candles(self, instrument: str, timeframe: str, df: pd.DataFrame) -> int:
        rows = [
            (instrument, timeframe, pd.Timestamp(r.time).tz_convert("UTC").isoformat(), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume) if pd.notna(r.volume) else None)
            for r in df.itertuples(index=False)
            if bool(getattr(r, "complete", True))
        ]

        def _go() -> int:
            assert self._conn is not None
            with self._lock:
                self._conn.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)", rows)
                self._conn.commit()
            return len(rows)

        return await asyncio.to_thread(_go)

    async def get_candles(self, instrument: str, timeframe: str, limit: int = 500) -> list[dict]:
        rows = await self.query("SELECT * FROM candles WHERE instrument=? AND timeframe=? ORDER BY time DESC LIMIT ?", (instrument, timeframe, limit))
        return list(reversed(rows))

    # ------------------------------------------------------------------ trades (always per user)
    async def insert_trade(self, user_id: int, t: dict) -> int:
        cols = ["broker_trade_id", "client_order_id", "instrument", "side", "units", "entry_price", "stop_loss", "take_profit", "opened_at", "thesis", "invalidation", "confidence", "audit_id", "source"]
        vals = tuple(iso(t[c]) if isinstance(t.get(c), datetime) else t.get(c) for c in cols)
        return await self.execute(f"INSERT OR IGNORE INTO trades (user_id, {','.join(cols)}, status) VALUES (?, {','.join('?' * len(cols))}, 'OPEN')", (user_id, *vals))

    async def open_trades(self, user_id: int) -> list[dict]:
        return await self.query("SELECT * FROM trades WHERE user_id=? AND status='OPEN' ORDER BY id", (user_id,))

    async def get_trade(self, user_id: int, broker_trade_id: str) -> dict | None:
        rows = await self.query("SELECT * FROM trades WHERE user_id=? AND broker_trade_id=?", (user_id, broker_trade_id))
        return rows[0] if rows else None

    async def update_trade_stop(self, user_id: int, broker_trade_id: str, stop_loss: float) -> None:
        await self.execute("UPDATE trades SET stop_loss=? WHERE user_id=? AND broker_trade_id=?", (stop_loss, user_id, broker_trade_id))

    async def close_trade_record(self, user_id: int, broker_trade_id: str, close_price: float | None, realized_pnl: float | None, reason: str, closed_at: datetime | None = None) -> None:
        await self.execute(
            "UPDATE trades SET status='CLOSED', closed_at=?, close_price=?, realized_pnl=?, close_reason=? WHERE user_id=? AND broker_trade_id=? AND status='OPEN'",
            (iso(closed_at or now_utc()), close_price, realized_pnl, reason, user_id, broker_trade_id),
        )

    async def recent_trades(self, user_id: int, limit: int = 10) -> list[dict]:
        return await self.query("SELECT * FROM trades WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))

    async def realized_pnl_since(self, user_id: int, since: datetime) -> float:
        rows = await self.query("SELECT COALESCE(SUM(realized_pnl),0) AS pnl FROM trades WHERE user_id=? AND status='CLOSED' AND closed_at>=?", (user_id, iso(since)))
        return float(rows[0]["pnl"])

    # ---- anonymised, system-wide views for the shared analysis (no user identity leaves these)
    async def aggregate_open_positions(self) -> list[dict]:
        return await self.query(
            "SELECT instrument, side, COUNT(*) AS accounts, ROUND(AVG(entry_price), 5) AS avg_entry, MIN(opened_at) AS oldest_opened_at "
            "FROM trades WHERE status='OPEN' GROUP BY instrument, side ORDER BY instrument"
        )

    async def recent_trades_anonymous(self, limit: int = 10) -> list[dict]:
        return await self.query(
            "SELECT instrument, side, entry_price, stop_loss, take_profit, opened_at, closed_at, close_price, status, thesis, invalidation, confidence, close_reason "
            "FROM trades ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    # ------------------------------------------------------------------ equity history
    async def log_equity(self, user_id: int, ts: datetime, equity: float, balance: float | None) -> None:
        await self.execute("INSERT OR REPLACE INTO equity_log (user_id, ts, equity, balance) VALUES (?,?,?,?)", (user_id, iso(ts), equity, balance))

    async def equity_history(self, user_id: int, since: datetime) -> list[dict]:
        return await self.query("SELECT ts, equity, balance FROM equity_log WHERE user_id=? AND ts>=? ORDER BY ts", (user_id, iso(since)))

    # ------------------------------------------------------------------ audit, verdicts, chat
    async def insert_audit(self, *, kind: str, instrument: str | None, model: str | None, prompt_hash: str | None, inputs: Any, tool_calls: Any, decision: Any, error: str | None = None, user_id: int | None = None) -> int:
        return await self.execute(
            "INSERT INTO claude_audit (ts,kind,user_id,instrument,model,prompt_hash,inputs,tool_calls,decision,error) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (iso(now_utc()), kind, user_id, instrument, model, prompt_hash, _json(inputs), _json(tool_calls), _json(decision), error),
        )

    async def insert_verdict(self, audit_id: int, user_id: int, verdict: Any, approved: bool, executed: bool = False, error: str | None = None) -> int:
        return await self.execute(
            "INSERT OR REPLACE INTO verdicts (audit_id,user_id,ts,approved,executed,verdict,error) VALUES (?,?,?,?,?,?,?)",
            (audit_id, user_id, iso(now_utc()), int(approved), int(executed), _json(verdict), error),
        )

    async def mark_verdict_executed(self, audit_id: int, user_id: int, error: str | None = None) -> None:
        await self.execute("UPDATE verdicts SET executed=?, error=? WHERE audit_id=? AND user_id=?", (0 if error else 1, error, audit_id, user_id))

    async def recent_audits(self, limit: int = 10, user_id: int | None = None) -> list[dict]:
        if user_id is None:
            return await self.query("SELECT * FROM claude_audit ORDER BY id DESC LIMIT ?", (limit,))
        return await self.query("SELECT * FROM claude_audit WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))

    async def add_chat(self, user_id: int | None, role: str, content: str) -> None:
        await self.execute("INSERT INTO chat_history (ts,user_id,role,content) VALUES (?,?,?,?)", (iso(now_utc()), user_id, role, content))

    async def recent_chat(self, user_id: int | None, limit: int = 10) -> list[dict]:
        rows = await self.query("SELECT role, content FROM chat_history WHERE user_id IS ? ORDER BY id DESC LIMIT ?", (user_id, limit))
        return list(reversed(rows))

    # ------------------------------------------------------------------ key/value state
    async def get_state(self, key: str, default: str | None = None) -> str | None:
        rows = await self.query("SELECT value FROM bot_state WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    async def set_state(self, key: str, value: str | None) -> None:
        await self.execute(
            "INSERT INTO bot_state (key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, iso(now_utc())),
        )


class UserDb:
    """A `Database` bound to one user: same call shapes as before multi-user, scoped by construction."""

    def __init__(self, db: Database, user_id: int) -> None:
        self.db, self.user_id = db, user_id

    async def insert_trade(self, t: dict) -> int:
        return await self.db.insert_trade(self.user_id, t)

    async def open_trades(self) -> list[dict]:
        return await self.db.open_trades(self.user_id)

    async def get_trade(self, broker_trade_id: str) -> dict | None:
        return await self.db.get_trade(self.user_id, broker_trade_id)

    async def update_trade_stop(self, broker_trade_id: str, stop_loss: float) -> None:
        await self.db.update_trade_stop(self.user_id, broker_trade_id, stop_loss)

    async def close_trade_record(self, broker_trade_id: str, close_price: float | None, realized_pnl: float | None, reason: str, closed_at: datetime | None = None) -> None:
        await self.db.close_trade_record(self.user_id, broker_trade_id, close_price, realized_pnl, reason, closed_at)

    async def recent_trades(self, limit: int = 10) -> list[dict]:
        return await self.db.recent_trades(self.user_id, limit)

    async def realized_pnl_since(self, since: datetime) -> float:
        return await self.db.realized_pnl_since(self.user_id, since)

    async def log_equity(self, ts: datetime, equity: float, balance: float | None) -> None:
        await self.db.log_equity(self.user_id, ts, equity, balance)

    async def equity_history(self, since: datetime) -> list[dict]:
        return await self.db.equity_history(self.user_id, since)

    async def insert_audit(self, **kw) -> int:
        return await self.db.insert_audit(user_id=self.user_id, **kw)

    async def add_chat(self, role: str, content: str) -> None:
        await self.db.add_chat(self.user_id, role, content)

    async def recent_chat(self, limit: int = 10) -> list[dict]:
        return await self.db.recent_chat(self.user_id, limit)


def next_utc_midnight(now: datetime) -> datetime:
    now = now.astimezone(timezone.utc)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


class ControlState:
    """Pause / kill latch and daily/weekly equity anchors, persisted so restarts can't erase them.

    One instance per scope: `scope=""` is the whole system, `scope="u12:"` is user 12.
    * manual pause: stays until resumed
    * auto pause (daily loss): until the next UTC midnight; resume is refused until then
    * kill: latched in the database until explicitly reset by an administrator
    """

    def __init__(self, db: Database, scope: str = "") -> None:
        self.db, self.scope = db, scope
        self.killed = False
        self.kill_reason = ""
        self.manual_paused = False
        self.auto_pause_until: datetime | None = None
        self.auto_pause_reason = ""
        self.day_key: str | None = None
        self.week_key: str | None = None
        self.day_start_equity: float | None = None
        self.week_start_equity: float | None = None

    def _k(self, key: str) -> str:
        return self.scope + key

    async def _set(self, key: str, value: str | None) -> None:
        await self.db.set_state(self._k(key), value)

    async def load(self) -> None:
        g = lambda k, d=None: self.db.get_state(self._k(k), d)  # noqa: E731
        self.killed = (await g("killed")) == "1"
        self.kill_reason = await g("kill_reason", "") or ""
        self.manual_paused = (await g("manual_paused")) == "1"
        until = await g("auto_pause_until")
        self.auto_pause_until = datetime.fromisoformat(until) if until else None
        self.auto_pause_reason = await g("auto_pause_reason", "") or ""
        self.day_key, self.week_key = await g("day_key"), await g("week_key")
        d, w = await g("day_start_equity"), await g("week_start_equity")
        self.day_start_equity = float(d) if d else None
        self.week_start_equity = float(w) if w else None

    def is_paused(self, now: datetime | None = None) -> bool:
        now = now or now_utc()
        return self.manual_paused or (self.auto_pause_until is not None and now < self.auto_pause_until)

    def label(self, now: datetime | None = None) -> str:
        if self.killed:
            return "KILLED"
        return "PAUSED" if self.is_paused(now) else "ACTIVE"

    async def pause(self) -> None:
        self.manual_paused = True
        await self._set("manual_paused", "1")

    async def auto_pause(self, until: datetime, reason: str) -> None:
        self.auto_pause_until, self.auto_pause_reason = until, reason
        await self._set("auto_pause_until", until.isoformat())
        await self._set("auto_pause_reason", reason)

    async def resume(self, now: datetime | None = None) -> tuple[bool, str]:
        now = now or now_utc()
        if self.killed:
            return False, "Kill-switch is latched. An administrator must reset it."
        if self.auto_pause_until is not None and now < self.auto_pause_until:
            return False, f"Auto-paused ({self.auto_pause_reason}) until {self.auto_pause_until:%Y-%m-%d %H:%M} UTC."
        self.manual_paused = False
        await self._set("manual_paused", "0")
        return True, "Trading resumed."

    async def kill(self, reason: str) -> None:
        self.killed, self.kill_reason = True, reason
        await self._set("killed", "1")
        await self._set("kill_reason", reason)

    async def reset_kill(self) -> None:
        self.killed, self.kill_reason = False, ""
        await self._set("killed", "0")
        await self._set("kill_reason", "")

    async def roll_periods(self, equity: float, now: datetime | None = None) -> tuple[float, float]:
        """Anchor day/week start equity on first sight of a new UTC day / ISO week."""
        now = (now or now_utc()).astimezone(timezone.utc)
        day_key = now.date().isoformat()
        iso_cal = now.isocalendar()
        week_key = f"{iso_cal.year}-W{iso_cal.week:02d}"
        if self.day_key != day_key or self.day_start_equity is None:
            self.day_key, self.day_start_equity = day_key, equity
            await self._set("day_key", day_key)
            await self._set("day_start_equity", repr(equity))
        if self.week_key != week_key or self.week_start_equity is None:
            self.week_key, self.week_start_equity = week_key, equity
            await self._set("week_key", week_key)
            await self._set("week_start_equity", repr(equity))
        return self.day_start_equity, self.week_start_equity
