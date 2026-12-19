"""Read-only data for the web UI: one user's dashboard and the superadmin's overview.

Everything here is a SELECT over a read-only connection. A user's summary only ever touches
rows with that user's id (plus the shared Claude proposals, which carry no user data).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_EQUITY_POINTS = 300


def _loads(text, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _ts(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _connect(db_path: str) -> sqlite3.Connection | None:
    if not Path(db_path).exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _states(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM bot_state")}


def control_view(states: dict[str, str], scope: str, now: datetime) -> dict:
    """Killed / paused / reason for one scope ('' = system, 'u12:' = user 12)."""
    killed = states.get(scope + "killed") == "1"
    until = _ts(states.get(scope + "auto_pause_until"))
    auto = until is not None and now < until
    manual = states.get(scope + "manual_paused") == "1"
    if killed:
        return {"state": "KILLED", "reason": states.get(scope + "kill_reason", ""), "paused_until": None}
    if auto:
        return {"state": "PAUSED", "reason": states.get(scope + "auto_pause_reason", ""), "paused_until": until.isoformat()}
    if manual:
        return {"state": "PAUSED", "reason": "Paused manually", "paused_until": None}
    return {"state": "ACTIVE", "reason": "", "paused_until": None}


def combined_state(states: dict[str, str], user_id: int, now: datetime) -> dict:
    """What actually applies to a user: the system latch overrides the user's own state."""
    system, user = control_view(states, "", now), control_view(states, f"u{user_id}:", now)
    if system["state"] != "ACTIVE":
        return {**system, "reason": ("System: " + system["reason"]).strip(": ") if system["reason"] else "Stopped by the administrator", "scope": "system"}
    return {**user, "scope": "user"}


def _decision_row(r: sqlite3.Row) -> dict:
    decision = _loads(r["decision"], {}) or {}
    verdict = _loads(r["verdict"], None)
    action = decision.get("action", "HOLD")
    if r["error"]:
        status = "error"
    elif action == "HOLD":
        status = "hold"
    elif r["approved"] is None:
        status = "skipped"  # no verdict for this user: paused, locked or not connected at the time
    elif not r["approved"]:
        status = "rejected"
    elif r["exec_error"]:
        status = "failed"
    else:
        status = "executed" if r["executed"] else "pending"
    return {
        "id": r["id"], "ts": r["ts"], "instrument": r["instrument"], "action": action,
        "confidence": decision.get("confidence"), "thesis": decision.get("thesis"), "invalidation": decision.get("invalidation"),
        "status": status, "reasons": (verdict or {}).get("reasons", []) if status == "rejected" else [],
        "error": r["error"] or r["exec_error"],
    }


def empty_user_summary(now: datetime) -> dict:
    return {"generated_at": now.isoformat(), "has_data": False, "bot": {"state": "UNKNOWN", "reason": "", "paused_until": None, "scope": "user", "last_cycle_at": None},
            "account": None, "loss": None, "equity": [], "open_trades": [], "decisions": [], "closed_trades": []}


def build_user_summary(db_path: str, user_id: int, now: datetime | None = None, decisions: int = 30, closed: int = 10) -> dict:
    now = now or datetime.now(timezone.utc)
    out = empty_user_summary(now)
    conn = _connect(db_path)
    if conn is None:
        return out
    try:
        states = _states(conn)
        account = _loads(states.get(f"u{user_id}:account"))
        bot = combined_state(states, user_id, now)
        if bot["state"] == "ACTIVE" and not account:
            bot["state"] = "UNKNOWN"  # nothing published yet: don't claim the agent is running for this account
        out["bot"] = {**bot, "last_cycle_at": states.get("last_cycle_at")}
        out["has_data"] = bool(account)
        if account:
            equity = float(account["equity"])
            day, week = float(account.get("day_start_equity") or equity), float(account.get("week_start_equity") or equity)
            day_pct = (equity - day) / day * 100 if day else 0.0
            week_pct = (equity - week) / week * 100 if week else 0.0
            out["account"] = {k: account.get(k) for k in ("ts", "balance", "equity", "unrealized_pnl", "currency", "env")}
            out["loss"] = {"day_pnl": equity - day, "day_pnl_pct": day_pct, "week_pnl": equity - week, "week_pnl_pct": week_pct,
                           "daily_loss_pct": max(0.0, -day_pct), "weekly_loss_pct": max(0.0, -week_pct)}
            info = {r["broker_trade_id"]: r for r in conn.execute("SELECT broker_trade_id, thesis, invalidation, confidence FROM trades WHERE user_id=? AND status='OPEN'", (user_id,))}
            out["open_trades"] = [{**t, "thesis": (info.get(str(t.get("trade_id"))) or {"thesis": None})["thesis"], "invalidation": (info.get(str(t.get("trade_id"))) or {"invalidation": None})["invalidation"]} for t in account.get("open_trades", [])]

        since = (now - timedelta(days=7)).isoformat()
        pts = [[r["ts"], r["equity"]] for r in conn.execute("SELECT ts, equity FROM equity_log WHERE user_id=? AND ts>=? ORDER BY ts", (user_id, since))]
        if len(pts) > MAX_EQUITY_POINTS:
            step = len(pts) / MAX_EQUITY_POINTS
            pts = [pts[int(i * step)] for i in range(MAX_EQUITY_POINTS - 1)] + [pts[-1]]
        out["equity"] = pts

        rows = conn.execute(
            "SELECT a.id, a.ts, a.instrument, a.decision, a.error, v.verdict, v.approved, v.executed, v.error AS exec_error "
            "FROM claude_audit a LEFT JOIN verdicts v ON v.audit_id = a.id AND v.user_id = ? WHERE a.kind='proposal' ORDER BY a.id DESC LIMIT ?",
            (user_id, decisions),
        )
        out["decisions"] = [_decision_row(r) for r in rows]
        rows = conn.execute(
            "SELECT broker_trade_id, instrument, side, units, entry_price, close_price, realized_pnl, opened_at, closed_at, close_reason FROM trades "
            "WHERE user_id=? AND status='CLOSED' ORDER BY closed_at DESC LIMIT ?",
            (user_id, closed),
        )
        out["closed_trades"] = [dict(r) for r in rows]
    except sqlite3.Error:
        return empty_user_summary(now)  # e.g. tables not created yet
    finally:
        conn.close()
    return out


def build_admin_overview(db_path: str, users: list[dict], brokers: dict[int, dict], now: datetime | None = None) -> dict:
    """Per-user health for the superadmin. `users`/`brokers` come from the accounts repo (no secrets)."""
    now = now or datetime.now(timezone.utc)
    out = {"generated_at": now.isoformat(), "system": {"state": "UNKNOWN", "reason": "", "last_cycle_at": None}, "counts": {}, "users": []}
    conn = _connect(db_path)
    states: dict[str, str] = {}
    if conn is not None:
        try:
            states = _states(conn)
        except sqlite3.Error:
            states = {}
        finally:
            conn.close()
    system = control_view(states, "", now)
    out["system"] = {**system, "last_cycle_at": states.get("last_cycle_at")}
    counts = {"active": 0, "invited": 0, "disabled": 0, "connected": 0}
    for u in users:
        counts[u["status"]] = counts.get(u["status"], 0) + 1
        broker = brokers.get(u["id"])
        account = _loads(states.get(f"u{u['id']}:account"))
        row = {"id": u["id"], "email": u["email"], "display_name": u["display_name"], "role": u["role"], "status": u["status"],
               "telegram_linked": bool(u["telegram_chat_id"]), "last_login_at": u["last_login_at"],
               "broker": {"env": broker["env"], "status": broker["status"], "last_error": broker["last_error"]} if broker else None,
               "state": None, "equity": None, "currency": None, "day_pnl_pct": None, "open_trades": None, "updated": None}
        if broker:
            counts["connected"] += 1
        if u["status"] == "active" and broker:
            row["state"] = combined_state(states, u["id"], now)["state"]
        if account:
            eq, day = float(account["equity"]), float(account.get("day_start_equity") or account["equity"])
            row.update(equity=eq, currency=account.get("currency"), day_pnl_pct=((eq - day) / day * 100) if day else 0.0, open_trades=len(account.get("open_trades", [])), updated=account.get("ts"))
        out["users"].append(row)
    out["counts"] = counts
    return out
