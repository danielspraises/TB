"""Dashboard web server (standard library only, nothing extra to install).

Security model. The dashboard can change settings and stop the bot, so:
- it listens on 127.0.0.1 only unless you pass --host AND set TB_DASH_PASSWORD;
- the Host header must be a name we expect (blocks DNS-rebinding attacks);
- every change (POST) needs a per-run secret token that only the page we serve
  knows, plus a JSON content type (blocks other websites from poking it);
- real-money trading (allow_live) cannot be enabled from here, only by editing
  config.toml by hand;
- everything shown is inserted into the page as text, never as HTML.
"""

from __future__ import annotations

import hmac
import json
import secrets
from base64 import b64decode
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .. import settings_edit
from ..status import iso, read_equity, read_events, read_status

HTML_PATH = Path(__file__).with_name("index.html")
LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}
MAX_BODY = 64 * 1024


def _host_only(host_header: str) -> str:
    host_header = host_header.strip().lower()
    if host_header.startswith("["):
        return host_header.split("]")[0] + "]"
    return host_header.rsplit(":", 1)[0] if ":" in host_header else host_header


class DashboardApp:
    def __init__(
        self,
        runtime_dir: str | Path = "runtime",
        config_path: str | Path = "config.toml",
        pause_file: str | Path = "PAUSE",
        kill_file: str | Path = "KILL",
        password: Optional[str] = None,
        extra_hosts: tuple[str, ...] = (),
    ):
        self.runtime_dir = Path(runtime_dir)
        self.config_path = Path(config_path)
        self.pause_file = Path(pause_file)
        self.kill_file = Path(kill_file)
        self.password = password or None
        self.allowed_hosts = LOOPBACK | {h.lower() for h in extra_hosts}
        self.token = secrets.token_urlsafe(24)

    # ---- plumbing --------------------------------------------------------
    @staticmethod
    def _json(status: int, payload: dict, extra: Optional[dict] = None):
        headers = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}
        headers.update(extra or {})
        return status, headers, json.dumps(payload).encode()

    def _authorized(self, headers: dict) -> bool:
        if not self.password:
            return True
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("basic "):
            return False
        try:
            _, _, supplied = b64decode(auth[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(supplied.encode(), self.password.encode())

    # ---- request handling ------------------------------------------------
    def handle(self, method: str, path: str, headers, body: bytes = b""):
        h = {k.lower(): v for k, v in dict(headers).items()}
        path = path.split("?", 1)[0]

        if _host_only(h.get("host", "")) not in self.allowed_hosts:
            return self._json(403, {"error": "Unexpected host name."})
        if not self._authorized(h):
            return self._json(401, {"error": "Password required."},
                              {"WWW-Authenticate": 'Basic realm="TB dashboard"'})

        if method == "GET":
            return self._get(path)
        if method == "POST":
            if not hmac.compare_digest(h.get("x-tb-token", ""), self.token):
                return self._json(403, {"error": "Missing or wrong security token. Reload the page."})
            if "application/json" not in h.get("content-type", ""):
                return self._json(400, {"error": "Expected JSON."})
            try:
                data = json.loads(body.decode() or "{}")
            except (ValueError, UnicodeDecodeError):
                return self._json(400, {"error": "Could not read the request."})
            if not isinstance(data, dict):
                return self._json(400, {"error": "Could not read the request."})
            return self._post(path, data)
        return self._json(405, {"error": "Method not allowed."})

    def _get(self, path: str):
        if path in ("/", "/index.html"):
            page = HTML_PATH.read_text(encoding="utf-8").replace("__TOKEN__", self.token)
            return 200, {
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": ("default-src 'none'; connect-src 'self'; "
                                            "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                            "img-src data:; frame-ancestors 'none'"),
            }, page.encode()
        if path == "/api/state":
            return self._json(200, self.state())
        if path == "/api/settings":
            return self._json(200, settings_edit.get_view(self.config_path))
        return self._json(404, {"error": "Not found."})

    def _post(self, path: str, data: dict):
        if path == "/api/settings":
            result = settings_edit.apply(self.config_path, data.get("values", {}))
            return self._json(200 if result["ok"] else 422, result)
        if path == "/api/pause":
            self.pause_file.write_text(iso(datetime.now(timezone.utc)))
            return self._json(200, self.state())
        if path == "/api/resume":
            self.pause_file.unlink(missing_ok=True)
            return self._json(200, self.state())
        if path == "/api/kill":
            if data.get("confirm") is not True:
                return self._json(400, {"error": "Confirmation required."})
            self.kill_file.write_text(iso(datetime.now(timezone.utc)))
            return self._json(200, self.state())
        return self._json(404, {"error": "Not found."})

    # ---- data ------------------------------------------------------------
    def state(self) -> dict:
        now = datetime.now(timezone.utc)
        status = read_status(self.runtime_dir, now)
        current = settings_edit.config_hash(self.config_path)
        return {
            "server_time": iso(now),
            "status": status,
            "events": read_events(self.runtime_dir, 100),
            "equity": read_equity(self.runtime_dir, 400),
            "config_changed": bool(status.get("config_hash") and current
                                   and status["config_hash"] != current
                                   and status["state"] in ("running", "paused", "stale")),
            "pause_requested": self.pause_file.exists(),
            "kill_pending": self.kill_file.exists(),
        }


def make_server(app: DashboardApp, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost", "::1") and not app.password:
        raise SystemExit("Refusing to listen on a non-local address without a password. "
                         "Set the TB_DASH_PASSWORD environment variable first.")

    class Handler(BaseHTTPRequestHandler):
        server_version = "TBDashboard"

        def _respond(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self.send_error(413)
                return
            body = self.rfile.read(length) if length else b""
            status, headers, payload = app.handle(method, self.path, self.headers, body)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._respond("GET")

        def do_POST(self) -> None:
            self._respond("POST")

        def log_message(self, *args) -> None:  # keep the console quiet
            pass

    return ThreadingHTTPServer((host, port), Handler)
