import asyncio
import threading

import pytest

from accounts.security import hash_password, hash_token
from tests.mu import build
from web.app import create_app
from web.bridge import Bridge

PW = "correct horse battery"
GOOD_TOKEN = "good-" + "t" * 30
ACCT = "101-001-7654321-001"


@pytest.fixture()
def env(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "w.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1), loop).result()
    admin = repo.create_user("admin@x.com", "Admin", "superadmin", None, None, password_hash=hash_password(PW), status="active")
    app = create_app(repo, vault, Bridge(loop), orch, path, live_armed=False)
    yield app, repo, orch, users[0], admin, path
    loop.call_soon_threadsafe(loop.stop)


def login(app, email, pw=PW):
    c = app.test_client()
    r = c.post("/api/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.json
    me = c.get("/api/me").json
    return c, {"X-CSRF-Token": me["csrf"]}, me


def test_login_logout_and_bad_credentials(env):
    app, repo, *_ = env
    c = app.test_client()
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/login", json={"email": "u0@x.com", "password": "nope-nope-nope"}).status_code == 401
    assert c.post("/api/login", json={"email": "ghost@x.com", "password": PW}).status_code == 401  # same answer for unknown users
    c, h, me = login(app, "u0@x.com")
    assert me["user"]["role"] == "user" and "token" not in str(me["broker"])
    cookie = c.get_cookie("tb_session")
    assert cookie.http_only and cookie.same_site == "Strict"
    assert c.post("/api/logout", json={}, headers=h).status_code == 200
    assert c.get("/api/me").status_code == 401


def test_login_throttling(env):
    app, *_ = env
    c = app.test_client()
    for _ in range(5):
        assert c.post("/api/login", json={"email": "u0@x.com", "password": "wrong-wrong-wrong"}).status_code == 401
    assert c.post("/api/login", json={"email": "u0@x.com", "password": PW}).status_code == 429  # even the right password is held


def test_csrf_origin_and_content_type(env):
    app, *_ = env
    c, h, _ = login(app, "u0@x.com")
    assert c.post("/api/me/pause", json={}).status_code == 403  # no CSRF header
    assert c.post("/api/me/pause", json={}, headers={"X-CSRF-Token": "x" * 22}).status_code == 403
    assert c.post("/api/me/pause", json={}, headers={**h, "Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/me/pause", data="x=1", headers={**h, "Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert c.post("/api/me/pause", json={}, headers={**h, "Origin": "http://localhost"}).status_code == 200


def test_security_headers(env):
    app, *_ = env
    r = app.test_client().get("/")
    assert "script-src 'self'" in r.headers["Content-Security-Policy"] and "unsafe-inline" not in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    assert app.test_client().get("/app.js").status_code == 200 and app.test_client().get("/app.css").status_code == 200


def test_roles_are_enforced(env):
    app, repo, *_ = env
    c, h, _ = login(app, "u0@x.com")
    for method, path in [("get", "/api/admin/overview"), ("get", "/api/admin/users"), ("get", "/api/admin/audit"), ("get", "/api/admin/settings")]:
        assert getattr(c, method)(path).status_code == 403
    assert c.post("/api/admin/users", json={"email": "z@x.com"}, headers=h).status_code == 403
    assert c.post("/api/admin/system/kill", json={"confirm": "KILL"}, headers=h).status_code == 403
    assert c.put("/api/admin/settings", json={"risk_pct_cap": 2}, headers=h).status_code == 403


def test_invite_flow_end_to_end(env):
    app, repo, *_ = env
    ac, ah, _ = login(app, "admin@x.com")
    r = ac.post("/api/admin/users", json={"email": "New@x.com", "display_name": "New"}, headers=ah)
    assert r.status_code == 201
    token = r.json["invite_url"].split("/invite/")[1]
    assert ac.post("/api/admin/users", json={"email": "new@x.com"}, headers=ah).status_code == 409
    anon = app.test_client()
    assert anon.get("/api/invite/" + token).json["email"] == "new@x.com"
    assert anon.post("/api/invite/accept", json={"token": token, "password": "short"}).status_code == 422
    assert anon.post("/api/invite/accept", json={"token": token, "password": PW}).status_code == 200
    assert anon.get("/api/me").json["user"]["email"] == "new@x.com"
    assert app.test_client().get("/api/invite/" + token).status_code == 404  # single use
    assert app.test_client().get("/api/invite/garbage").status_code == 404
    assert "invite_hash" not in str(ac.get("/api/admin/users").json) and token not in str(ac.get("/api/admin/users").json)


def test_no_self_signup(env):
    app, *_ = env
    c = app.test_client()
    assert c.post("/api/signup", json={"email": "x@x.com", "password": PW}).status_code in (404, 405)
    assert c.post("/api/invite/accept", json={"token": "", "password": PW}).status_code == 404


def test_user_settings_respect_caps(env):
    app, repo, *_ = env
    c, h, _ = login(app, "u0@x.com")
    assert c.put("/api/me/settings", json={"risk_pct": 0.3, "max_open_positions": 2}, headers=h).json["effective"]["risk_pct"] == 0.3
    r = c.put("/api/me/settings", json={"risk_pct": 0.9}, headers=h)
    assert r.status_code == 422 and "at most" in r.json["error"]
    assert c.put("/api/me/settings", json={"min_confidence": 0.2}, headers=h).status_code == 422
    assert c.put("/api/me/settings", json={"risk_pct": "lots"}, headers=h).status_code == 422
    assert repo.get_user_settings(c.get("/api/me").json["user"]["id"]).risk_pct == 0.3  # rejected values weren't stored


def test_admin_settings_change_and_audit(env):
    app, repo, *_ = env
    c, h, _ = login(app, "admin@x.com")
    r = c.put("/api/admin/settings", json={"risk_pct_cap": 0.25, "enabled_pairs": ["EUR_USD"]}, headers=h)
    assert r.status_code == 200 and "risk_pct_cap" in r.json["changed"]
    assert repo.get_system_settings().risk_pct_cap == 0.25
    assert c.put("/api/admin/settings", json={"daily_loss_pct_cap": 9}, headers=h).status_code == 422  # not below weekly
    assert c.put("/api/admin/settings", json={"claude_model_analysis": "bad model!"}, headers=h).status_code == 422
    assert c.put("/api/admin/settings", json={"allow_live": True}, headers=h).status_code == 422  # server not armed
    assert any(a["action"] == "system_settings" for a in c.get("/api/admin/audit").json["entries"])
    u, uh, me = login(app, "u0@x.com")
    assert u.put("/api/me/settings", json={"risk_pct": 0.3}, headers=uh).status_code == 422  # new cap applies to users at once


def test_broker_connect_never_returns_or_stores_plaintext_token(env):
    app, repo, orch, uid, admin, path = env
    c, h, _ = login(app, "u0@x.com")
    assert c.put("/api/me/broker", json={"env": "practice", "account_id": "nope", "token": GOOD_TOKEN}, headers=h).status_code == 422
    assert c.put("/api/me/broker", json={"env": "practice", "account_id": ACCT, "token": "short"}, headers=h).status_code == 422
    r = c.put("/api/me/broker", json={"env": "practice", "account_id": ACCT, "token": "bad-" + "t" * 30}, headers=h)
    assert r.status_code == 422 and "unauthorized" not in r.get_data(as_text=True)  # upstream error text isn't echoed
    r = c.put("/api/me/broker", json={"env": "practice", "account_id": ACCT, "token": GOOD_TOKEN}, headers=h)
    assert r.status_code == 200 and GOOD_TOKEN not in r.get_data(as_text=True)
    assert GOOD_TOKEN not in c.get("/api/me").get_data(as_text=True)
    assert GOOD_TOKEN not in open(path, "rb").read().decode("latin1")  # encrypted at rest
    assert repo.get_broker(uid)["oanda_account_id"] == ACCT


def test_live_requires_arming_permission_and_acknowledgement(env):
    app, repo, orch, uid, admin, path = env
    c, h, _ = login(app, "u0@x.com")
    body = {"env": "live", "account_id": ACCT, "token": GOOD_TOKEN, "acknowledge": "YES_I_UNDERSTAND"}
    assert c.put("/api/me/broker", json=body, headers=h).status_code == 403  # not armed / not allowed
    assert c.get("/api/me").json["live_available"] is False


def test_live_flow_when_armed_and_allowed(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "l.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1, live_armed=True), loop).result()
    from accounts.settings_models import SystemSettings
    repo.set_system_settings(SystemSettings(allow_live=True, ai_mode="claude"))
    app = create_app(repo, vault, Bridge(loop), orch, path, live_armed=True)
    c, h, _ = login(app, "u0@x.com")
    body = {"env": "live", "account_id": ACCT, "token": GOOD_TOKEN}
    assert c.put("/api/me/broker", json=body, headers=h).status_code == 422  # no acknowledgement
    assert c.put("/api/me/broker", json={**body, "acknowledge": "YES_I_UNDERSTAND"}, headers=h).status_code == 200
    loop.call_soon_threadsafe(loop.stop)


def test_controls_need_a_broker_and_flatten_needs_confirmation(env):
    app, repo, orch, uid, admin, path = env
    c, h, _ = login(app, "u0@x.com")
    assert c.post("/api/me/flatten", json={}, headers=h).status_code == 422
    assert c.post("/api/me/flatten", json={"confirm": "FLATTEN"}, headers=h).status_code == 200
    repo.delete_broker(uid)
    assert c.post("/api/me/pause", json={}, headers=h).status_code == 409


def test_users_only_see_their_own_data(env):
    app, repo, orch, uid, admin, path = env
    ac, ah, _ = login(app, "admin@x.com")
    s = ac.get("/api/me/summary").json
    assert s["account"] is None and s["open_trades"] == []  # the admin has no account; user 0's data doesn't leak
    assert app.test_client().get("/api/me/summary").status_code == 401


def test_password_change_signs_out_other_sessions(env):
    app, *_ = env
    c1, h1, _ = login(app, "u0@x.com")
    c2, h2, _ = login(app, "u0@x.com")
    assert c1.put("/api/me/password", json={"current": "wrong-wrong-wrong", "new": "another long passphrase"}, headers=h1).status_code == 403
    assert c1.put("/api/me/password", json={"current": PW, "new": "another long passphrase"}, headers=h1).status_code == 200
    assert c2.get("/api/me").status_code == 401 and c1.get("/api/me").status_code == 200
    assert app.test_client().post("/api/login", json={"email": "u0@x.com", "password": "another long passphrase"}).status_code == 200


def test_admin_user_management_guards(env):
    app, repo, orch, uid, admin, path = env
    c, h, _ = login(app, "admin@x.com")
    assert c.post(f"/api/admin/users/{admin}/disable", json={}, headers=h).status_code == 409  # not yourself
    assert c.post(f"/api/admin/users/{uid}/disable", json={}, headers=h).status_code == 200
    assert app.test_client().post("/api/login", json={"email": "u0@x.com", "password": PW}).status_code == 401
    assert c.post(f"/api/admin/users/{uid}/enable", json={}, headers=h).status_code == 200
    assert c.post("/api/admin/users/999/disable", json={}, headers=h).status_code == 404
    assert c.post("/api/admin/system/kill", json={}, headers=h).status_code == 422  # typed confirmation required
    assert c.post("/api/admin/system/kill", json={"confirm": "KILL"}, headers=h).status_code == 200
    ov = c.get("/api/admin/overview").json
    assert ov["system"]["state"] == "KILLED"
    assert c.post("/api/admin/system/reset-kill", json={"confirm": "RESET"}, headers=h).status_code == 200


def test_telegram_link_code_is_hashed_and_single_use(env):
    app, repo, orch, uid, admin, path = env
    c, h, _ = login(app, "u0@x.com")
    code = c.post("/api/me/telegram/link", json={}, headers=h).json["code"]
    assert repo.consume_link_code(hash_token(code)) == uid
    with open(path, "rb") as f:
        assert code.encode() not in f.read()
