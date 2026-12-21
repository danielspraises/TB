"""Flask app: login, user dashboard/settings/broker connection, superadmin console.

Security model
- Sessions: random token in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is stored.
- CSRF: every state-changing request must be JSON, carry X-CSRF-Token (per session) and, when the
  browser sends an Origin, that Origin must match the Host.
- Login throttling: 5 failures / 15 min per (client, email) and per client; verification time is
  uniform for unknown users.
- Secrets never leave the server: broker tokens are encrypted at rest and never returned by any
  endpoint; invite links are shown once.
- Every user endpoint is scoped by the session's user id; admin endpoints check the role.
"""

from __future__ import annotations

import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, g, jsonify, make_response, request, send_file
from pydantic import ValidationError

from accounts.repo import AccountsRepo
from accounts.security import (
    TokenVault,
    VaultError,
    hash_password,
    hash_token,
    new_link_code,
    new_token,
    validate_email,
    validate_password,
    verify_password,
)
from accounts.settings_models import SystemSettings, UserSettings, effective_limits
from web.bridge import Bridge
from web.summary import build_admin_overview, build_user_summary

COOKIE = "tb_session"
SESSION_TTL = timedelta(hours=12)
INVITE_TTL = timedelta(hours=72)
LINK_TTL = timedelta(minutes=15)
LIVE_ACK = "YES_I_UNDERSTAND"
ACCOUNT_ID_RE = re.compile(r"^\d{3}-\d{3}-\d{4,12}-\d{3}$")
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
APP_HTML = Path(__file__).parent / "app.html"
APP_JS = Path(__file__).parent / "app.js"
APP_CSS = Path(__file__).parent / "app.css"


class Throttle:
    """Sliding-window failure counter (in memory: fine for one process)."""

    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit, self.window, self.clock = limit, window_s, clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str) -> deque[float]:
        q, now = self._hits[key], self.clock()
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._prune(key)) >= self.limit

    def fail(self, key: str) -> None:
        with self._lock:
            self._prune(key).append(self.clock())

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def create_app(
    repo: AccountsRepo,
    vault: TokenVault,
    bridge: Bridge,
    orchestrator: Any,
    db_path: str,
    cookie_secure: bool = False,
    public_base_url: str = "http://127.0.0.1:8080",
    live_armed: bool = False,
    telegram_bot_name: str | None = None,
    claude_key_configured: bool = False,
    ctrader: Any | None = None,
    metaapi: Any | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Flask:
    app = Flask(__name__)
    orch_ = orchestrator
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    login_throttle = Throttle(5, 900, clock)
    ip_throttle = Throttle(20, 900, clock)
    code_throttle = Throttle(10, 900, clock)

    # ------------------------------------------------------------------ helpers
    def err(message: str, status: int = 400, **extra: Any) -> Response:
        return make_response(jsonify({"error": message, **extra}), status)

    def client_ip() -> str:
        return request.remote_addr or "?"  # behind a reverse proxy configure it to set REMOTE_ADDR

    def start_session(user_id: int) -> Response:
        token, csrf = new_token(), new_token(16)
        repo.create_session(user_id, hash_token(token), csrf, SESSION_TTL)
        repo.touch_login(user_id)
        resp = make_response(jsonify({"ok": True}))
        resp.set_cookie(COOKIE, token, max_age=int(SESSION_TTL.total_seconds()), httponly=True, samesite="Strict", secure=cookie_secure, path="/")
        return resp

    def origin_ok() -> bool:
        origin = request.headers.get("Origin")
        if not origin:
            return True  # non-browser client; it still needs the CSRF header or a JSON login
        return re.sub(r"^https?://", "", origin).rstrip("/") == request.host

    def json_body() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    @app.before_request
    def guard() -> Response | None:
        if request.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            if not request.is_json:
                return err("JSON required", 415)
            if not origin_ok():
                return err("cross-origin request refused", 403)
        return None

    @app.after_request
    def headers(resp: Response) -> Response:
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def current_session() -> dict | None:
        token = request.cookies.get(COOKIE)
        return repo.get_session(hash_token(token)) if token else None

    def auth(role: str | None = None) -> Callable:
        def deco(fn: Callable) -> Callable:
            @wraps(fn)
            def wrapper(*a: Any, **kw: Any) -> Response:
                sess = current_session()
                if sess is None:
                    return err("not signed in", 401)
                if request.method not in ("GET", "HEAD"):
                    sent = request.headers.get("X-CSRF-Token", "")
                    if not sent or sent != sess["csrf"]:
                        return err("bad CSRF token", 403)
                if role and sess["role"] != role:
                    return err("not allowed", 403)
                g.sess = sess
                g.uid = sess["user_id"]
                return fn(*a, **kw)

            return wrapper

        return deco

    def audit(action: str, detail: str = "") -> None:
        repo.add_audit(g.uid, action, detail[:500])

    # ------------------------------------------------------------------ static
    @app.get("/")
    def index() -> Response:
        return send_file(APP_HTML, mimetype="text/html")

    @app.get("/app.js")
    def js() -> Response:
        return send_file(APP_JS, mimetype="text/javascript")

    @app.get("/app.css")
    def css() -> Response:
        return send_file(APP_CSS, mimetype="text/css")

    @app.get("/api/session")
    def session_state() -> Response:
        return jsonify({"signed_in": current_session() is not None})

    @app.get("/healthz")
    def health() -> Response:
        return jsonify({"ok": True})

    # ------------------------------------------------------------------ public auth
    @app.post("/api/login")
    def login() -> Response:
        body = json_body()
        email = str(body.get("email", "")).strip().lower()[:254]
        password = str(body.get("password", ""))[:256]
        ip, pair = client_ip(), f"{client_ip()}|{email}"
        if login_throttle.blocked(pair) or ip_throttle.blocked(ip):
            return err("Too many attempts. Try again in a few minutes.", 429)
        user = repo.get_user_by_email(email, include_secret=True) if email else None
        ok = verify_password(password, user["password_hash"] if user else None)  # constant work either way
        if not (ok and user and user["status"] == "active"):
            login_throttle.fail(pair)
            ip_throttle.fail(ip)
            return err("Incorrect email or password.", 401)
        login_throttle.clear(pair)
        return start_session(user["id"])

    @app.get("/api/invite/<token>")
    def invite_info(token: str) -> Response:
        if code_throttle.blocked(client_ip()):
            return err("Too many attempts.", 429)
        user = repo.find_user_by_invite(hash_token(token))
        if not user:
            code_throttle.fail(client_ip())
            return err("This invitation is invalid or has expired. Ask your administrator for a new one.", 404)
        return jsonify({"email": user["email"], "display_name": user["display_name"]})

    @app.post("/api/invite/accept")
    def invite_accept() -> Response:
        body = json_body()
        if code_throttle.blocked(client_ip()):
            return err("Too many attempts.", 429)
        user = repo.find_user_by_invite(hash_token(str(body.get("token", ""))))
        if not user:
            code_throttle.fail(client_ip())
            return err("This invitation is invalid or has expired.", 404)
        try:
            validate_password(str(body.get("password", "")))
        except ValueError as e:
            return err(str(e), 422)
        repo.set_password(user["id"], hash_password(str(body["password"])))
        repo.add_audit(user["id"], "invite_accepted", user["email"])
        return start_session(user["id"])

    @app.post("/api/logout")
    @auth()
    def logout() -> Response:
        repo.delete_session(hash_token(request.cookies.get(COOKIE, "")))
        resp = make_response(jsonify({"ok": True}))
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ------------------------------------------------------------------ me
    def settings_payload(uid: int) -> dict:
        system = repo.get_system_settings()
        user = repo.get_user_settings(uid)
        lim = effective_limits(system, user)
        return {
            "caps": {"risk_pct": system.risk_pct_cap, "daily_loss_pct": system.daily_loss_pct_cap, "weekly_loss_pct": system.weekly_loss_pct_cap,
                     "max_open_positions": system.max_open_positions_cap, "min_confidence": system.min_confidence_floor},
            "values": user.model_dump(),
            "effective": {"risk_pct": lim.max_risk_pct, "daily_loss_pct": lim.max_daily_loss_pct, "weekly_loss_pct": lim.max_weekly_loss_pct,
                          "max_open_positions": lim.max_open_positions, "min_confidence": lim.min_confidence},
            "pairs": system.enabled_pairs,
            "timeframe": system.analysis_timeframe,
        }

    @app.get("/api/me")
    @auth()
    def me() -> Response:
        s = g.sess
        system = repo.get_system_settings()
        return jsonify({
            "user": {"id": s["user_id"], "email": s["email"], "display_name": s["display_name"], "role": s["role"], "telegram_linked": bool(s["telegram_chat_id"])},
            "csrf": s["csrf"],
            "broker": repo.get_broker(s["user_id"]),
            "settings": settings_payload(s["user_id"]),
            "ctrader_available": ctrader is not None,
            "metaapi_available": metaapi is not None,
            "live_available": bool(live_armed and system.allow_live and system.ai_mode == "claude"),
            "ai_mode": system.ai_mode,
        })

    @app.get("/api/me/summary")
    @auth()
    def my_summary() -> Response:
        out = build_user_summary(db_path, g.uid)
        out["ai_mode"] = repo.get_system_settings().ai_mode
        return jsonify(out)

    @app.put("/api/me/settings")
    @auth()
    def put_settings() -> Response:
        body = json_body()
        allowed = {k: body.get(k) for k in UserSettings.model_fields if k in body}
        try:
            new = UserSettings(**allowed)
        except ValidationError as e:
            return err("Invalid value: " + "; ".join(x["msg"] for x in e.errors()), 422)
        problems = new.violations(repo.get_system_settings())
        if problems:
            return err("Not allowed: " + "; ".join(problems), 422, violations=problems)
        repo.set_user_settings(g.uid, new)
        audit("user_settings", str(new.model_dump()))
        bridge.call(orch_.invalidate_user(g.uid))
        return jsonify(settings_payload(g.uid))

    @app.put("/api/me/password")
    @auth()
    def change_password() -> Response:
        body = json_body()
        user = repo.get_user(g.uid, include_secret=True)
        if not user or not verify_password(str(body.get("current", "")), user["password_hash"]):
            return err("Current password is incorrect.", 403)
        try:
            validate_password(str(body.get("new", "")))
        except ValueError as e:
            return err(str(e), 422)
        repo.set_password(g.uid, hash_password(str(body["new"])))
        repo.delete_user_sessions(g.uid, keep=hash_token(request.cookies.get(COOKIE, "")))
        audit("password_changed")
        return jsonify({"ok": True})

    # ---- broker connection
    def live_gate(body: dict) -> Response | None:
        system = repo.get_system_settings()
        if not (live_armed and system.allow_live and system.ai_mode == "claude"):
            return err("Live trading is not enabled on this system. Connect a practice account.", 403)
        if body.get("acknowledge") != LIVE_ACK:
            return err(f"Type {LIVE_ACK} to confirm you understand the risk of trading real money.", 422)
        return None

    def drop_cloud_account(row: dict | None) -> None:
        """Stop the MetaApi account (and its billing) when a user disconnects or switches away."""
        if row and row.get("broker") == "metaapi" and metaapi is not None:
            try:
                bridge.call(metaapi.remove(row["oanda_account_id"]), timeout=60)
            except Exception:  # noqa: BLE001
                app.logger.warning("could not remove MetaApi account for user %s", g.uid)

    def save_broker(broker: str, label: str, env: str, account_id: str, secret: str) -> Response:
        if repo.count_open_trades(g.uid) and (repo.get_broker(g.uid) or {}).get("oanda_account_id") != account_id:
            return err("Close your open trades before switching to a different account.", 409)
        try:
            summary = bridge.call(orch_.verify_broker(broker, env, account_id, secret), timeout=60)
        except PermissionError as e:
            return err(str(e), 403)
        except Exception as e:  # noqa: BLE001 - never echo the exception text: it could contain request details
            app.logger.warning("broker verification failed for user %s: %s", g.uid, type(e).__name__)
            return err(f"{label} rejected those credentials (or couldn't be reached). Check the details and try again.", 422)
        old = repo.get_broker(g.uid)
        repo.upsert_broker(g.uid, env, account_id, vault.encrypt(secret), summary.currency, broker=broker)
        if old and (old.get("broker"), old.get("oanda_account_id")) != (broker, account_id):
            drop_cloud_account(old)
        bridge.call(orch_.invalidate_user(g.uid))
        audit("broker_connected", f"{broker} {env} {account_id[:7]}…")
        return jsonify({"broker": repo.get_broker(g.uid)})

    @app.put("/api/me/broker")
    @auth()
    def put_broker() -> Response:
        body = json_body()
        broker = str(body.get("broker", "oanda"))
        if broker == "ctrader":
            return put_ctrader(body)
        if broker == "metaapi":
            return put_metaapi(body)
        if broker == "sim":
            return save_broker("sim", "Simulator", "practice", f"sim-{g.uid}", "sim")
        if broker != "oanda":
            return err("Unknown broker.", 422)
        env = str(body.get("env", "practice"))
        account_id = str(body.get("account_id", "")).strip()
        token = str(body.get("token", "")).strip()
        if env not in ("practice", "live"):
            return err("env must be practice or live", 422)
        if not ACCOUNT_ID_RE.match(account_id):
            return err("The account ID looks like 101-001-1234567-001.", 422)
        if not (20 <= len(token) <= 200) or re.search(r"\s", token):
            return err("That doesn't look like an OANDA API token.", 422)
        if env == "live":
            refused = live_gate(body)
            if refused:
                return refused
        return save_broker("oanda", "OANDA", env, account_id, token)

    # ---- cTrader: OAuth consent -> pick an account. Tokens never go to the browser.
    ct_lock = threading.Lock()
    ct_states: dict[str, tuple[int, float]] = {}  # state -> (user id, expiry)
    ct_pending: dict[int, dict] = {}  # user id -> {"tokens", "accounts", "expires"}
    CT_TTL = 600.0

    def ct_prune(now: float) -> None:
        for k in [k for k, v in ct_states.items() if v[1] < now]:
            del ct_states[k]
        for k in [k for k, v in ct_pending.items() if v["expires"] < now]:
            del ct_pending[k]

    @app.get("/api/ctrader/status")
    @auth()
    def ctrader_status() -> Response:
        return jsonify({"available": ctrader is not None})

    @app.post("/api/me/ctrader/start")
    @auth()
    def ctrader_start() -> Response:
        if ctrader is None:
            return err("cTrader connections are not set up on this system yet. Ask the administrator.", 503)
        state, now = new_token(), time.time()
        with ct_lock:
            ct_prune(now)
            ct_states[state] = (g.uid, now + CT_TTL)
            ct_pending.pop(g.uid, None)
        audit("ctrader_connect_started")
        return jsonify({"url": ctrader.auth_url(state)})

    @app.get("/api/ctrader/callback")
    def ctrader_callback() -> Response:
        # Spotware sends the browser back here from another site, so the SameSite=Strict session cookie is NOT sent.
        # The user is identified only by the one-time `state` issued above; nothing sensitive is shown on this response.
        def back(flag: str) -> Response:
            return make_response("", 302, {"Location": f"/#/connect-ctrader/{flag}"})

        code, state = request.args.get("code", ""), request.args.get("state", "")
        if state == "cli":  # the one-time command-line login (python main.py --ctrader-token): just show the code to copy
            ok = bool(re.fullmatch(r"[\w.~\-]{4,512}", code))
            text = f"Copy this code into the terminal window, then press Enter:\n\n{code}\n" if ok else "No valid code in this address. Start again from the terminal.\n"
            return Response(text, 200, {"Content-Type": "text/plain; charset=utf-8"})
        now = time.time()
        with ct_lock:
            ct_prune(now)
            entry = ct_states.pop(state, None)
        if ctrader is None or entry is None or not code or len(code) > 512:
            return back("expired")
        uid = entry[0]
        try:
            tokens = bridge.call(ctrader.exchange(code), timeout=30)
            accounts = bridge.call(ctrader.list_accounts(tokens.access_token), timeout=45)
        except Exception as e:  # noqa: BLE001
            app.logger.warning("cTrader authorisation failed for user %s: %s", uid, type(e).__name__)
            return back("failed")
        with ct_lock:
            ct_pending[uid] = {"tokens": tokens, "accounts": accounts, "expires": time.time() + CT_TTL}
        return back("choose")

    @app.get("/api/me/ctrader/accounts")
    @auth()
    def ctrader_accounts() -> Response:
        with ct_lock:
            ct_prune(time.time())
            pending = ct_pending.get(g.uid)
        if not pending:
            return jsonify({"accounts": [], "expired": True})
        return jsonify({"accounts": pending["accounts"], "expired": False})

    def put_metaapi(body: dict) -> Response:
        if metaapi is None:
            return err("MetaTrader connections are not set up on this system yet. Ask the administrator.", 503)
        env = str(body.get("env", "practice"))
        platform = str(body.get("platform", "mt5"))
        login = str(body.get("login", "")).strip()
        password = str(body.get("password", ""))
        server = str(body.get("server", "")).strip()
        if env not in ("practice", "live") or platform not in ("mt4", "mt5"):
            return err("Choose practice or live, and MT4 or MT5.", 422)
        if not re.fullmatch(r"\d{3,12}", login):
            return err("The MT login is the number you use to sign in to MetaTrader.", 422)
        if not (1 <= len(password) <= 100) or not re.fullmatch(r"[\w .\-]{2,80}", server):
            return err("Enter your MT password and the exact server name shown in MetaTrader (e.g. Broker-Demo).", 422)
        if env == "live":
            refused = live_gate(body)
            if refused:
                return refused
        if repo.count_open_trades(g.uid):
            return err("Close your open trades before switching to a different account.", 409)
        try:
            acct_id = bridge.call(metaapi.provision(f"tb-user{g.uid}-{login}", login, password, server, platform), timeout=180)
        except Exception as e:  # noqa: BLE001 - never echo: the text could contain the password
            app.logger.warning("MetaApi provisioning failed for user %s: %s", g.uid, type(e).__name__)
            return err("Couldn't log in to that MetaTrader account. Check the login, password and exact server name.", 422)
        resp = save_broker("metaapi", "MetaTrader", env, acct_id, "metaapi")
        if resp.status_code != 200:
            try:
                bridge.call(metaapi.remove(acct_id), timeout=60)  # don't leave a billed account behind
            except Exception:  # noqa: BLE001
                pass
        audit("metatrader_provisioned", f"{platform} {env} login {login[:3]}…")
        return resp

    def put_ctrader(body: dict) -> Response:
        account_id = str(body.get("account_id", "")).strip()
        with ct_lock:
            ct_prune(time.time())
            pending = ct_pending.get(g.uid)
        if ctrader is None or not pending:
            return err("The cTrader sign-in expired. Press Connect with cTrader again.", 409)
        chosen = next((a for a in pending["accounts"] if a["account_id"] == account_id), None)
        if chosen is None:
            return err("Pick one of the accounts from the list.", 422)
        if chosen["env"] == "live":
            refused = live_gate(body)
            if refused:
                return refused
        resp = save_broker("ctrader", "cTrader", chosen["env"], account_id, pending["tokens"].to_json())
        if resp.status_code == 200:
            with ct_lock:
                ct_pending.pop(g.uid, None)
        return resp

    @app.delete("/api/me/broker")
    @auth()
    def delete_broker() -> Response:
        if repo.count_open_trades(g.uid):
            return err("Flatten your open trades first, then disconnect.", 409)
        old = repo.get_broker(g.uid)
        repo.delete_broker(g.uid)
        drop_cloud_account(old)
        bridge.call(orch_.invalidate_user(g.uid))
        audit("broker_disconnected")
        return jsonify({"ok": True})

    # ---- controls
    def control(name: str) -> Response:
        if not repo.get_broker(g.uid):
            return err("Connect your trading account first.", 409)
        msg = bridge.call(getattr(orch_, name)(g.uid), timeout=90)
        audit(name)
        return jsonify({"message": msg})

    @app.post("/api/me/pause")
    @auth()
    def pause() -> Response:
        return control("pause_user")

    @app.post("/api/me/resume")
    @auth()
    def resume() -> Response:
        return control("resume_user")

    @app.post("/api/me/flatten")
    @auth()
    def flatten() -> Response:
        if json_body().get("confirm") != "FLATTEN":
            return err("Type FLATTEN to confirm.", 422)
        return control("flatten_user")

    # ---- telegram
    @app.post("/api/me/telegram/link")
    @auth()
    def telegram_link() -> Response:
        code = new_link_code()
        repo.create_link_code(g.uid, hash_token(code), LINK_TTL)
        return jsonify({"code": code, "expires_in_minutes": int(LINK_TTL.total_seconds() // 60), "bot": telegram_bot_name})

    @app.delete("/api/me/telegram")
    @auth()
    def telegram_unlink() -> Response:
        repo.set_telegram(g.uid, None)
        audit("telegram_unlinked")
        return jsonify({"ok": True})

    # ------------------------------------------------------------------ admin
    def brokers_by_user() -> dict[int, dict]:
        out = {}
        for u in repo.list_users():
            b = repo.get_broker(u["id"])
            if b:
                out[u["id"]] = b
        return out

    @app.get("/api/admin/overview")
    @auth("superadmin")
    def admin_overview() -> Response:
        data = build_admin_overview(db_path, repo.list_users(), brokers_by_user())
        data["live_armed"] = live_armed
        data["claude_key_configured"] = claude_key_configured
        data["settings"] = repo.get_system_settings().model_dump()
        return jsonify(data)

    @app.get("/api/admin/settings")
    @auth("superadmin")
    def admin_get_settings() -> Response:
        return jsonify({"settings": repo.get_system_settings().model_dump(), "live_armed": live_armed, "claude_key_configured": claude_key_configured})

    @app.put("/api/admin/settings")
    @auth("superadmin")
    def admin_put_settings() -> Response:
        body = json_body()
        current = repo.get_system_settings().model_dump()
        merged = {**current, **{k: body[k] for k in current if k in body}}
        try:
            new = SystemSettings(**merged)
        except ValidationError as e:
            return err("Invalid value: " + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()), 422)
        if new.ai_mode != "claude" and new.allow_live:
            return err("Allow live accounts needs the AI mode set to Claude. Turn off live first or choose Claude.", 422)
        if new.ai_mode == "claude" and not claude_key_configured:
            return err("Claude mode needs ANTHROPIC_API_KEY in the server's .env (then restart). Stay on a test mode until then.", 422)
        if new.allow_live and not live_armed:
            return err("Live trading must first be armed in the server environment (LIVE_TRADING_ARMED).", 422)
        if new.allow_live and not current["allow_live"] and body.get("confirm_live") != LIVE_ACK:
            return err(f"Type {LIVE_ACK} to allow live accounts.", 422)
        repo.set_system_settings(new)
        changes = {k: (current[k], v) for k, v in new.model_dump().items() if current[k] != v}
        audit("system_settings", str(changes))
        return jsonify({"settings": new.model_dump(), "changed": sorted(changes)})

    @app.get("/api/admin/users")
    @auth("superadmin")
    def admin_users() -> Response:
        return jsonify({"users": build_admin_overview(db_path, repo.list_users(), brokers_by_user())["users"]})

    def invite_url(token: str) -> str:
        return f"{public_base_url.rstrip('/')}/#/invite/{token}"

    @app.post("/api/admin/users")
    @auth("superadmin")
    def admin_create_user() -> Response:
        body = json_body()
        try:
            email = validate_email(str(body.get("email", "")))
        except ValueError as e:
            return err(str(e), 422)
        name = str(body.get("display_name", "")).strip()[:80] or email.split("@")[0]
        role = "superadmin" if body.get("role") == "superadmin" else "user"
        if repo.get_user_by_email(email):
            return err("A user with that email already exists.", 409)
        token = new_token()
        uid = repo.create_user(email, name, role, hash_token(token), datetime.now(timezone.utc) + INVITE_TTL)
        audit("user_invited", f"{email} as {role}")
        return jsonify({"id": uid, "invite_url": invite_url(token), "expires_in_hours": int(INVITE_TTL.total_seconds() // 3600)}), 201

    def target_user(uid: int) -> dict | None:
        return repo.get_user(uid)

    @app.post("/api/admin/users/<int:uid>/reinvite")
    @auth("superadmin")
    def admin_reinvite(uid: int) -> Response:
        u = target_user(uid)
        if not u:
            return err("No such user", 404)
        token = new_token()
        repo.set_invite(uid, hash_token(token), datetime.now(timezone.utc) + INVITE_TTL)
        audit("user_reinvited", u["email"])
        return jsonify({"invite_url": invite_url(token), "expires_in_hours": int(INVITE_TTL.total_seconds() // 3600)})

    @app.post("/api/admin/users/<int:uid>/<action>")
    @auth("superadmin")
    def admin_user_action(uid: int, action: str) -> Response:
        u = target_user(uid)
        if not u:
            return err("No such user", 404)
        if action == "disable":
            if uid == g.uid:
                return err("You can't disable your own account.", 409)
            if u["role"] == "superadmin" and repo.count_superadmins() <= 1:
                return err("That is the last superadmin.", 409)
            repo.set_status(uid, "disabled")
            repo.delete_user_sessions(uid)
            bridge.call(orch_.invalidate_user(uid))
            audit("user_disabled", u["email"])
            return jsonify({"ok": True, "note": "Trading for this user has stopped. Existing trades keep their stop-loss/take-profit at the broker."})
        if action == "enable":
            repo.set_status(uid, "active" if u["status"] == "disabled" else u["status"])
            audit("user_enabled", u["email"])
            return jsonify({"ok": True})
        if action == "reset-kill":
            bridge.call(orch_.reset_user_kill(uid))
            audit("user_kill_reset", u["email"])
            return jsonify({"ok": True})
        if action == "kill":
            msg = bridge.call(orch_.kill_user(uid, f"administrator ({g.sess['email']})"), timeout=90)
            audit("user_killed", u["email"])
            return jsonify({"message": msg})
        return err("unknown action", 404)

    @app.post("/api/admin/system/<action>")
    @auth("superadmin")
    def admin_system(action: str) -> Response:
        body = json_body()
        if action == "kill":
            if body.get("confirm") != "KILL":
                return err("Type KILL to confirm.", 422)
            msg = bridge.call(orch_.kill_all(f"administrator ({g.sess['email']})"), timeout=120)
        elif action == "reset-kill":
            if body.get("confirm") != "RESET":
                return err("Type RESET to confirm.", 422)
            bridge.call(orch_.reset_system_kill())
            msg = "System kill-switch cleared. Users resume on their own (resume) if they were paused."
        elif action == "pause":
            msg = bridge.call(orch_.pause_all())
        elif action == "resume":
            msg = bridge.call(orch_.resume_all())
        else:
            return err("unknown action", 404)
        audit("system_" + action)
        return jsonify({"message": msg})

    @app.get("/api/admin/audit")
    @auth("superadmin")
    def admin_audit() -> Response:
        return jsonify({"entries": repo.list_audit(100)})

    return app
