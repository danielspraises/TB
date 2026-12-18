"""SQLite persistence (WAL mode) with async helpers, plus persisted control state.

Uses the stdlib `sqlite3` driver run in a worker thread (`asyncio.to_thread`) behind a
lock, so the event loop is never blocked and no extra dependency is needed.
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
CREATE TABLE IF NOT EXISTS candles (
    instrument TEXT NOT NULL, timeframe TEXT NOT NULL, time TEXT NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL,
    PRIMARY KEY (instrument, timeframe, time)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broker_trade_id TEXT UNIQUE,
    client_order_id TEXT UNIQUE,
    instrument TEXT NOT NULL, side TEXT NOT NULL, units REAL NOT NULL,
    entry_price REAL, stop_loss REAL, take_profit REAL,
    opened_at TEXT, closed_at TEXT, close_price REAL, realized_pnl REAL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    thesis TEXT, invalidation TEXT, confidence REAL, audit_id INTEGER,
    close_reason TEXT, source TEXT DEFAULT 'agent'
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE TABLE IF NOT EXISTS claude_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, kind TEXT NOT NULL, instrument TEXT, model TEXT,
    prompt_hash TEXT, inputs TEXT, tool_calls TEXT, decision TEXT, verdict TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, user_id INTEGER, role TEXT NOT NULL, content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS equity_log (
    ts TEXT PRIMARY KEY, equity REAL NOT NULL, balance REAL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _json(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, default=str)


class Database:
    def __init__(self, path: str = "data/fx_agent.db") -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:
        await asyncio.to_thread(self._connect)

    def _connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(SCHEMA)
        conn.commit()
        self._conn = conn

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                if self._conn:
                    self._conn.close()
                    self._conn = None

        await asyncio.to_thread(_close)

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
            (
                instrument,
                timeframe,
                pd.Timestamp(r.time).tz_convert("UTC").isoformat(),
                float(r.open),
                float(r.high),
                float(r.low),
                float(r.close),
                float(r.volume) if pd.notna(r.volume) else None,
            )
            for r in df.itertuples(index=False)
            if bool(getattr(r, "complete", True))
        ]

        def _go() -> int:
            assert self._conn is not None
            with self._lock:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)", rows
                )
                self._conn.commit()
            return len(rows)

        return await asyncio.to_thread(_go)

    async def get_candles(self, instrument: str, timeframe: str, limit: int = 500) -> list[dict]:
        rows = await self.query(
            "SELECT * FROM candles WHERE instrument=? AND timeframe=? ORDER BY time DESC LIMIT ?",
            (instrument, timeframe, limit),
        )
        return list(reversed(rows))

    # ------------------------------------------------------------------ trades
    async def insert_trade(self, t: dict) -> int:
        cols = [
            "broker_trade_id", "client_order_id", "instrument", "side", "units", "entry_price",
            "stop_loss", "take_profit", "opened_at", "thesis", "invalidation", "confidence",
            "audit_id", "source",
        ]
        vals = tuple(_iso(t[c]) if isinstance(t.get(c), datetime) else t.get(c) for c in cols)
        return await self.execute(
            f"INSERT OR IGNORE INTO trades ({','.join(cols)}, status) VALUES ({','.join('?' * len(cols))}, 'OPEN')",
            vals,
        )

    async def open_trades(self) -> list[dict]:
        return await self.query("SELECT * FROM trades WHERE status='OPEN' ORDER BY id")

    async def get_trade(self, broker_trade_id: str) -> dict | None:
        rows = await self.query("SELECT * FROM trades WHERE broker_trade_id=?", (broker_trade_id,))
        return rows[0] if rows else None

    async def update_trade_stop(self, broker_trade_id: str, stop_loss: float) -> None:
        await self.execute("UPDATE trades SET stop_loss=? WHERE broker_trade_id=?", (stop_loss, broker_trade_id))

    async def close_trade_record(
        self,
        broker_trade_id: str,
        close_price: float | None,
        realized_pnl: float | None,
        reason: str,
        closed_at: datetime | None = None,
    ) -> None:
        await self.execute(
            "UPDATE trades SET status='CLOSED', closed_at=?, close_price=?, realized_pnl=?, close_reason=? "
            "WHERE broker_trade_id=? AND status='OPEN'",
            (_iso(closed_at or _now()), close_price, realized_pnl, reason, broker_trade_id),
        )

    async def recent_trades(self, limit: int = 10) -> list[dict]:
        return await self.query("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))

    async def realized_pnl_since(self, since: datetime) -> float:
        rows = await self.query(
            "SELECT COALESCE(SUM(realized_pnl),0) AS pnl FROM trades WHERE status='CLOSED' AND closed_at>=?",
            (_iso(since),),
        )
        return float(rows[0]["pnl"])

    # ------------------------------------------------------------------ audit & chat
    async def insert_audit(
        self,
        *,
        kind: str,
        instrument: str | None,
        model: str | None,
        prompt_hash: str | None,
        inputs: Any,
        tool_calls: Any,
        decision: Any,
        verdict: Any = None,
        error: str | None = None,
    ) -> int:
        return await self.execute(
            "INSERT INTO claude_audit (ts,kind,instrument,model,prompt_hash,inputs,tool_calls,decision,verdict,error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_iso(_now()), kind, instrument, model, prompt_hash, _json(inputs), _json(tool_calls), _json(decision), _json(verdict), error),
        )

    async def set_audit_verdict(self, audit_id: int, verdict: Any) -> None:
        await self.execute("UPDATE claude_audit SET verdict=? WHERE id=?", (_json(verdict), audit_id))

    async def recent_audits(self, limit: int = 10) -> list[dict]:
        return await self.query("SELECT * FROM claude_audit ORDER BY id DESC LIMIT ?", (limit,))

    async def add_chat(self, user_id: int | None, role: str, content: str) -> None:
        await self.execute(
            "INSERT INTO chat_history (ts,user_id,role,content) VALUES (?,?,?,?)",
            (_iso(_now()), user_id, role, content),
        )

    async def recent_chat(self, user_id: int | None, limit: int = 10) -> list[dict]:
        rows = await self.query(
            "SELECT role, content FROM chat_history WHERE user_id IS ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        return list(reversed(rows))

    # ------------------------------------------------------------------ equity history (dashboard)
    async def log_equity(self, ts: datetime, equity: float, balance: float | None) -> None:
        await self.execute("INSERT OR REPLACE INTO equity_log (ts,equity,balance) VALUES (?,?,?)", (_iso(ts), equity, balance))

    async def equity_history(self, since: datetime) -> list[dict]:
        return await self.query("SELECT ts, equity, balance FROM equity_log WHERE ts>=? ORDER BY ts", (_iso(since),))

    # ------------------------------------------------------------------ key/value state
    async def get_state(self, key: str, default: str | None = None) -> str | None:
        rows = await self.query("SELECT value FROM bot_state WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    async def set_state(self, key: str, value: str | None) -> None:
        await self.execute(
            "INSERT INTO bot_state (key,value,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, _iso(_now())),
        )


def next_utc_midnight(now: datetime) -> datetime:
    now = now.astimezone(timezone.utc)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


class ControlState:
    """Pause / kill latch and daily/weekly equity anchors, persisted so restarts can't erase them.

    * manual pause: stays until /resume
    * auto pause (daily loss): until the next UTC midnight, /resume is refused until then
    * kill: latched in the database; only `main.py --reset-kill` (manual action) clears it
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self.killed = False
        self.kill_reason = ""
        self.manual_paused = False
        self.auto_pause_until: datetime | None = None
        self.auto_pause_reason = ""
        self.day_key: str | None = None
        self.week_key: str | None = None
        self.day_start_equity: float | None = None
        self.week_start_equity: float | None = None

    async def load(self) -> None:
        g = self.db.get_state
        self.killed = (await g("killed")) == "1"
        self.kill_reason = await g("kill_reason", "") or ""
        self.manual_paused = (await g("manual_paused")) == "1"
        until = await g("auto_pause_until")
        self.auto_pause_until = datetime.fromisoformat(until) if until else None
        self.auto_pause_reason = await g("auto_pause_reason", "") or ""
        self.day_key = await g("day_key")
        self.week_key = await g("week_key")
        d, w = await g("day_start_equity"), await g("week_start_equity")
        self.day_start_equity = float(d) if d else None
        self.week_start_equity = float(w) if w else None

    # ------------------------------------------------------------------ queries
    def is_paused(self, now: datetime | None = None) -> bool:
        now = now or _now()
        return self.manual_paused or (self.auto_pause_until is not None and now < self.auto_pause_until)

    def label(self, now: datetime | None = None) -> str:
        if self.killed:
            return "KILLED"
        return "PAUSED" if self.is_paused(now) else "ACTIVE"

    # ------------------------------------------------------------------ transitions
    async def pause(self) -> None:
        self.manual_paused = True
        await self.db.set_state("manual_paused", "1")

    async def auto_pause(self, until: datetime, reason: str) -> None:
        self.auto_pause_until, self.auto_pause_reason = until, reason
        await self.db.set_state("auto_pause_until", until.isoformat())
        await self.db.set_state("auto_pause_reason", reason)

    async def resume(self, now: datetime | None = None) -> tuple[bool, str]:
        now = now or _now()
        if self.killed:
            return False, "Kill-switch is latched. Restart manually with --reset-kill to clear it."
        if self.auto_pause_until is not None and now < self.auto_pause_until:
            return False, f"Auto-paused ({self.auto_pause_reason}) until {self.auto_pause_until:%Y-%m-%d %H:%M} UTC."
        self.manual_paused = False
        await self.db.set_state("manual_paused", "0")
        return True, "Trading resumed."

    async def kill(self, reason: str) -> None:
        self.killed, self.kill_reason = True, reason
        await self.db.set_state("killed", "1")
        await self.db.set_state("kill_reason", reason)

    async def reset_kill(self) -> None:
        self.killed, self.kill_reason = False, ""
        await self.db.set_state("killed", "0")
        await self.db.set_state("kill_reason", "")

    async def roll_periods(self, equity: float, now: datetime | None = None) -> tuple[float, float]:
        """Anchor day/week start equity on first sight of a new UTC day / ISO week."""
        now = (now or _now()).astimezone(timezone.utc)
        day_key = now.date().isoformat()
        iso = now.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        if self.day_key != day_key or self.day_start_equity is None:
            self.day_key, self.day_start_equity = day_key, equity
            await self.db.set_state("day_key", day_key)
            await self.db.set_state("day_start_equity", repr(equity))
        if self.week_key != week_key or self.week_start_equity is None:
            self.week_key, self.week_start_equity = week_key, equity
            await self.db.set_state("week_key", week_key)
            await self.db.set_state("week_start_equity", repr(equity))
        return self.day_start_equity, self.week_start_equity
