"""Dashboard web server (standard library only, nothing extra to install).

Security model. The dashboard can change settings and stop the bot, so:
- it listens on 127.0.0.1 only. For phones and other computers, expose it with a
  PRIVATE tunnel (Tailscale Serve) that forwards to 127.0.0.1, list that address
  in config.toml [dashboard] allowed_hosts, and set a password (set_remote.bat);
- a password is required whenever remote access is on; it is stored only as a
  salted hash, and repeated wrong guesses lock the client out for a minute;
- the Host header must be a name we expect (blocks DNS-rebinding attacks);
- every change (POST) needs a per-run secret token that only the page we serve
  knows, plus a JSON content type (blocks other websites from poking it);
- real-money trading (allow_live) cannot be enabled from here, only by editing
  config.toml by hand;
- everything shown is inserted into the page as text, never as HTML.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from base64 import b64decode
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .. import settings_edit
from ..status import iso, read_equity, read_events, read_status
from . import auth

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
        password_file: str | Path = "dashboard_auth.json",
        lockout: Optional[auth.Lockout] = None,
    ):
        self.runtime_dir = Path(runtime_dir)
        self.config_path = Path(config_path)
        self.pause_file = Path(pause_file)
        self.kill_file = Path(kill_file)
        self.password = password or None
        self.password_file = Path(password_file)
        self.extra_hosts = tuple(h.lower() for h in extra_hosts)
        self.allowed_hosts = LOOPBACK | set(self.extra_hosts)
        self.token = secrets.token_urlsafe(24)
        self.lockout = lockout or auth.Lockout()
        self._verified: dict[str, float] = {}  # sha256(Authorization header) -> expiry

    @property
    def has_password(self) -> bool:
        return bool(self.password) or auth.load_record(self.password_file) is not None

    # ---- plumbing --------------------------------------------------------
    @staticmethod
    def _json(status: int, payload: dict, extra: Optional[dict] = None):
        headers = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}
        headers.update(extra or {})
        return status, headers, json.dumps(payload).encode()

    def _password_ok(self, supplied: str) -> bool:
        if self.password and hmac.compare_digest(supplied.encode(), self.password.encode()):
            return True
        record = auth.load_record(self.password_file)
        return record is not None and auth.check_password(supplied, record)

    def _authorized(self, headers: dict, client: str = "-"):
        """Returns (ok, retry_after_seconds). The password file is re-read on every
        request, so setting a password while the dashboard runs takes effect at once."""
        if not self.has_password:
            return True, 0
        wait = self.lockout.retry_after(client)
        if wait:
            return False, wait
        header = headers.get("authorization", "")
        now = time.monotonic()
        key = hashlib.sha256(header.encode()).hexdigest()
        if header and self._verified.get(key, 0) > now:  # skip the slow hash on repeat polls
            return True, 0
        ok = False
        if header.lower().startswith("basic "):
            try:
                _, _, supplied = b64decode(header[6:]).decode().partition(":")
                ok = self._password_ok(supplied)
            except Exception:
                ok = False
        if ok:
            self.lockout.succeeded(client)
            if len(self._verified) > 200:
                self._verified.clear()
            self._verified[key] = now + 600
            return True, 0
        if header:  # a browser's first, header-less request is not a wrong guess
            self.lockout.failed(client)
        return False, 0

    # ---- request handling ------------------------------------------------
    def handle(self, method: str, path: str, headers, body: bytes = b"", client: str = "-"):
        h = {k.lower(): v for k, v in dict(headers).items()}
        path = path.split("?", 1)[0]

        if _host_only(h.get("host", "")) not in self.allowed_hosts:
            return self._json(403, {"error": "Unexpected host name."})
        ok, wait = self._authorized(h, client)
        if wait:
            return self._json(429, {"error": f"Too many wrong passwords. Try again in {wait} seconds."},
                              {"Retry-After": str(wait)})
        if not ok:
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
    remote = host not in ("127.0.0.1", "localhost", "::1") or bool(app.extra_hosts)
    if remote and not app.has_password:
        raise SystemExit("Remote access is switched on but no dashboard password is set, so the "
                         "dashboard will not start. Run set_remote.bat (or "
                         "python scripts\\setup_remote.py) to set one.")

    class Handler(BaseHTTPRequestHandler):
        server_version = "TBDashboard"

        def _respond(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self.send_error(413)
                return
            body = self.rfile.read(length) if length else b""
            status, headers, payload = app.handle(method, self.path, self.headers, body,
                                                  client=self.client_address[0])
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
