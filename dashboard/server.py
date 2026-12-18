"""Read-only monitoring dashboard.

* Reads the agent's SQLite database through a read-only connection. It cannot write to it,
  and there is no code path from this module to the broker, Claude or the control state.
* GET only. Every other method answers 405.
* Binds to 127.0.0.1 by default. Binding to any other address requires DASHBOARD_TOKEN,
  otherwise the server refuses to start.
* Standard library only (no extra dependencies).
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)

INDEX_HTML = Path(__file__).with_name("index.html")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}
MAX_EQUITY_POINTS = 300


# --------------------------------------------------------------------------- data
def _loads(text: str | None, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _parse_ts(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def empty_summary(now: datetime) -> dict:
    return {
        "generated_at": now.isoformat(),
        "has_data": False,
        "config": None,
        "bot": {"state": "UNKNOWN", "reason": "", "paused_until": None, "last_cycle_at": None},
        "account": None,
        "loss": None,
        "equity": [],
        "open_trades": [],
        "decisions": [],
        "closed_trades": [],
    }


def _decision_row(r: sqlite3.Row) -> dict:
    decision = _loads(r["decision"], {}) or {}
    verdict = _loads(r["verdict"], None)
    action = decision.get("action", "HOLD")
    if r["error"]:
        status = "error"
    elif action == "HOLD":
        status = "hold"
    elif verdict is None:
        status = "pending"
    else:
        status = "executed" if verdict.get("approved") else "rejected"
    return {
        "id": r["id"],
        "ts": r["ts"],
        "instrument": r["instrument"],
        "action": action,
        "confidence": decision.get("confidence"),
        "thesis": decision.get("thesis"),
        "invalidation": decision.get("invalidation"),
        "status": status,
        "reasons": (verdict or {}).get("reasons", []) if status == "rejected" else [],
        "error": r["error"],
        "model": r["model"],
    }


def build_summary(db_path: str, now: datetime | None = None, decisions: int = 30, closed: int = 10) -> dict:
    now = now or datetime.now(timezone.utc)
    out = empty_summary(now)
    if not Path(db_path).exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        log.exception("dashboard could not open the database")
        return out
    conn.row_factory = sqlite3.Row
    try:
        state = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM bot_state")}
        config = _loads(state.get("config"))
        account = _loads(state.get("account"))

        killed = state.get("killed") == "1"
        until = _parse_ts(state.get("auto_pause_until"))
        auto = until is not None and now < until
        manual = state.get("manual_paused") == "1"
        if killed:
            label, reason = "KILLED", state.get("kill_reason", "")
        elif auto:
            label, reason = "PAUSED", state.get("auto_pause_reason", "")
        elif manual:
            label, reason = "PAUSED", "Paused manually"
        else:
            label, reason = "ACTIVE", ""
        if label == "ACTIVE" and not account:
            label = "UNKNOWN"  # nothing published yet: don't claim the agent is running
        out["bot"] = {"state": label, "reason": reason, "paused_until": until.isoformat() if auto else None, "last_cycle_at": state.get("last_cycle_at")}
        out["config"] = config
        out["has_data"] = bool(account or config)

        if account:
            equity = float(account["equity"])
            day, week = float(account.get("day_start_equity") or equity), float(account.get("week_start_equity") or equity)
            day_pnl, week_pnl = equity - day, equity - week
            day_pct = day_pnl / day * 100 if day else 0.0
            week_pct = week_pnl / week * 100 if week else 0.0
            out["account"] = {k: account.get(k) for k in ("ts", "balance", "equity", "unrealized_pnl", "currency")}
            out["loss"] = {
                "day_pnl": day_pnl,
                "day_pnl_pct": day_pct,
                "week_pnl": week_pnl,
                "week_pnl_pct": week_pct,
                "daily_loss_pct": max(0.0, -day_pct),
                "weekly_loss_pct": max(0.0, -week_pct),
            }
            thesis = {r["broker_trade_id"]: r for r in conn.execute("SELECT broker_trade_id, thesis, invalidation, confidence, source FROM trades WHERE status='OPEN'")}
            trades = []
            for t in account.get("open_trades", []):
                extra = thesis.get(str(t.get("trade_id")))
                trades.append({**t, "thesis": extra["thesis"] if extra else None, "invalidation": extra["invalidation"] if extra else None, "confidence": extra["confidence"] if extra else None})
            out["open_trades"] = trades

        since = (now - timedelta(days=7)).astimezone(timezone.utc).isoformat()
        pts = [[r["ts"], r["equity"]] for r in conn.execute("SELECT ts, equity FROM equity_log WHERE ts>=? ORDER BY ts", (since,))]
        if len(pts) > MAX_EQUITY_POINTS:
            step = len(pts) / MAX_EQUITY_POINTS
            pts = [pts[int(i * step)] for i in range(MAX_EQUITY_POINTS - 1)] + [pts[-1]]
        out["equity"] = pts

        rows = conn.execute("SELECT id, ts, instrument, model, decision, verdict, error FROM claude_audit WHERE kind='proposal' ORDER BY id DESC LIMIT ?", (decisions,))
        out["decisions"] = [_decision_row(r) for r in rows]

        rows = conn.execute(
            "SELECT broker_trade_id, instrument, side, units, entry_price, close_price, realized_pnl, opened_at, closed_at, close_reason, thesis "
            "FROM trades WHERE status='CLOSED' ORDER BY closed_at DESC LIMIT ?",
            (closed,),
        )
        out["closed_trades"] = [dict(r) for r in rows]
    except sqlite3.Error:
        log.exception("dashboard query failed")  # e.g. tables not created yet: serve the empty view
        return empty_summary(now)
    finally:
        conn.close()
    return out


# --------------------------------------------------------------------------- http
def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class DashboardServer:
    def __init__(self, db_path: str, host: str = "127.0.0.1", port: int = 8765, token: str = "") -> None:
        if not _is_loopback(host) and not token:
            raise ValueError("DASHBOARD_TOKEN is required when the dashboard listens on a non-local address")
        self.db_path, self.host, self.token = db_path, host, token
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "fx-dashboard"
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # noqa: D401 - keep the console quiet
                log.debug("dashboard: " + fmt, *args)

            def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _authorised(self) -> bool:
                if not outer.token:
                    return True
                supplied = ""
                header = self.headers.get("Authorization", "")
                if header.lower().startswith("bearer "):
                    supplied = header[7:].strip()
                if not supplied:
                    supplied = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
                return hmac.compare_digest(supplied.encode(), outer.token.encode())

            def do_GET(self):  # noqa: N802
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    self._send(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
                elif path == "/healthz":
                    self._send(200, b"ok", "text/plain; charset=utf-8")
                elif path == "/api/summary":
                    if not self._authorised():
                        self._send(401, b'{"error":"unauthorised"}', "application/json", {"WWW-Authenticate": "Bearer"})
                        return
                    try:
                        body = json.dumps(build_summary(outer.db_path), default=str).encode()
                    except Exception:  # noqa: BLE001
                        log.exception("dashboard summary failed")
                        self._send(500, b'{"error":"internal error"}', "application/json")
                        return
                    self._send(200, body, "application/json")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")

            do_HEAD = do_GET  # noqa: N815

            def _method_not_allowed(self):
                self._send(405, b"read-only dashboard", "text/plain; charset=utf-8", {"Allow": "GET, HEAD"})

            do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _method_not_allowed  # noqa: N815

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="dashboard", daemon=True)
        self._thread.start()
        log.info("dashboard on http://%s:%s (read-only)", self.host, self.port)

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread:
            self._thread.join(timeout=3)
