import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from accounts.security import hash_password
from brokers.base import BrokerError
from brokers.ctrader_auth import TokenSet, auth_url, exchange_code, refresh_tokens
from brokers.ctrader_service import CTraderService
from brokers.ctrader_transport import CTraderConnection
from brokers.factory import EncryptedFile, build_market_feed, make_broker_factory
from main import ctrader_token_wizard, parse_auth_code
from tests.ctrader_fakes import NOW, FakeConnection, FakeMessages, FakeServer
from tests.mu import build
from web.app import create_app
from web.bridge import Bridge

PW = "correct horse battery"


# ---------------------------------------------------------------- auth module
def test_auth_url_and_token_exchange():
    u = auth_url("cid", "http://127.0.0.1:8080/api/ctrader/callback", "st4te")
    assert u.startswith("https://id.ctrader.com/") and "client_id=cid" in u and "state=st4te" in u and "scope=trading" in u and "redirect_uri=http%3A%2F%2F127.0.0.1%3A8080" in u
    seen = []

    def http_get(url):
        seen.append(url)
        return {"accessToken": "A", "refreshToken": "R", "expiresIn": 100}

    t = asyncio.run(exchange_code("CODE", "cid", "sec", "http://x/cb", http_get=http_get, now=NOW))
    assert t == TokenSet("A", "R", NOW + timedelta(seconds=100)) and "grant_type=authorization_code" in seen[0] and "code=CODE" in seen[0]
    r = asyncio.run(refresh_tokens("R", "cid", "sec", http_get=lambda u: {"accessToken": "A2", "expiresIn": 5}, now=NOW))
    assert r.access_token == "A2" and r.refresh_token == "R"  # keeps the old refresh token if none returned


def test_token_errors_do_not_leak_secrets():
    with pytest.raises(BrokerError) as e:
        asyncio.run(exchange_code("CODE", "cid", "TOPSECRET", "http://x/cb", http_get=lambda u: {"errorCode": "ACCESS_DENIED"}))
    assert "TOPSECRET" not in str(e.value) and "ACCESS_DENIED" in str(e.value)


def test_tokenset_roundtrip_and_refresh_window():
    t = TokenSet("a", "b", NOW + timedelta(hours=3))
    assert TokenSet.from_json(t.to_json()) == t and t.needs_refresh(NOW) and not TokenSet("a", "b", NOW + timedelta(days=5)).needs_refresh(NOW)
    with pytest.raises(BrokerError):
        TokenSet.from_json("not json")


# ---------------------------------------------------------------- transport (real sockets, JSON framing)
def test_transport_framing_correlation_and_errors():
    async def go():
        m = FakeMessages()

        async def handle(reader, writer):
            try:
                while True:
                    n = int.from_bytes(await reader.readexactly(4), "big")
                    name, f, cid = m.unwrap(await reader.readexactly(n))
                    if name == "Boom":
                        reply = m.wrap(NS(_name="ErrorRes", errorCode="NOPE", description="bad"), cid)
                    elif name == "Heartbeat":
                        continue
                    else:
                        reply = m.wrap(NS(_name=name + "Res", echo=f.x), cid)
                    writer.write(len(reply).to_bytes(4, "big") + reply)
                    await writer.drain()
            except asyncio.IncompleteReadError:
                pass

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        c = CTraderConnection("127.0.0.1", port, m, use_tls=False, heartbeat_s=0.05, request_timeout=2)
        await c.connect()
        seen = []
        c.add_listener(lambda n, msg: seen.append(n))
        a, b = await asyncio.gather(c.request(NS(_name="Ping", x=1)), c.request(NS(_name="Ping", x=2)))  # interleaved, matched by id
        assert (a[0], a[1].echo, b[1].echo) == ("PingRes", 1, 2)
        with pytest.raises(BrokerError, match="NOPE"):
            await c.request(NS(_name="Boom"))
        await asyncio.sleep(0.15)  # heartbeats flow without disturbing anything
        server.close()
        await c.close()
        await server.wait_closed()
        with pytest.raises((ConnectionError, BrokerError)):
            await c.request(NS(_name="Ping", x=3))

    asyncio.run(go())


# ---------------------------------------------------------------- service
def svc_with(server=None):
    server = server or FakeServer()
    orig = server.handle

    def handle(m):
        if m._name == "GetAccountListByAccessToken":
            return "Res", NS(ctidTraderAccount=[NS(ctidTraderAccountId=4242, isLive=False, traderLogin=9001, brokerTitleShort="Acme"), NS(ctidTraderAccountId=4243, isLive=True, traderLogin=9002, brokerTitleShort="Acme")])
        return orig(m)

    server.handle = handle
    s = CTraderService("cid", "sec", "http://127.0.0.1:8080/api/ctrader/callback", messages=FakeMessages(), connection_factory=lambda h, p, m: FakeConnection(server),
                       http_get=lambda u: {"accessToken": "valid-token", "refreshToken": "R", "expiresIn": 2592000})
    return s, server


def test_service_lists_accounts_once_and_builds_adapters():
    s, srv = svc_with()
    accounts = asyncio.run(s.list_accounts("valid-token"))
    assert [(a["account_id"], a["env"]) for a in accounts] == [("4243", "live"), ("4242", "practice")] or [(a["account_id"], a["env"]) for a in accounts] == [("4242", "practice"), ("4243", "live")]
    assert len(accounts) == 2  # seen on both hosts, listed once
    saved = []

    async def on_secret(t):
        saved.append(t)

    ad = s.make_adapter("practice", "4242", TokenSet("valid-token", "R", NOW + timedelta(days=9)).to_json(), on_secret)
    assert asyncio.run(ad.get_account_summary()).balance == 10000
    with pytest.raises(BrokerError):
        s.make_adapter("live", "4243", TokenSet("a", "b", NOW).to_json(), None, live_armed=False)


def test_factory_dispatch_and_market_feed(tmp_path):
    s, _ = svc_with()
    f = make_broker_factory(False, s)
    with pytest.raises(BrokerError):
        f("nope", "practice", "1", "x")
    with pytest.raises(BrokerError):
        make_broker_factory(False, None)("ctrader", "practice", "4242", "{}")
    assert f("ctrader", "practice", "4242", TokenSet("a", "b", NOW + timedelta(days=9)).to_json()).__class__.__name__ == "CTraderAdapter"

    class V:  # reversible stand-in for the vault
        encrypt = staticmethod(lambda t: t[::-1])
        decrypt = staticmethod(lambda t: t[::-1])

    store = EncryptedFile(str(tmp_path / "t.enc"), V)
    cfg = NS(data_broker="ctrader", ctrader_data_access_token="", ctrader_data_refresh_token="", ctrader_data_account_id="4242", ctrader_data_env="practice", oanda_data_token="", oanda_data_account_id="", oanda_data_env="practice")
    with pytest.raises(BrokerError, match="--ctrader-token"):
        build_market_feed(cfg, V, s, store, False)
    store.save(TokenSet("a", "b", NOW + timedelta(days=9)).to_json())
    assert (tmp_path / "t.enc").read_text() != TokenSet("a", "b", NOW + timedelta(days=9)).to_json()  # not stored in clear
    assert build_market_feed(cfg, V, s, store, False).__class__.__name__ == "CTraderAdapter"
    with pytest.raises(BrokerError):
        build_market_feed(NS(**{**vars(cfg), "data_broker": "oanda"}), V, s, store, False)  # no OANDA feed configured


def test_wizard_and_code_parsing(tmp_path):
    assert parse_auth_code("http://127.0.0.1:8080/api/ctrader/callback?code=ABC123&state=cli") == "ABC123" and parse_auth_code("  XYZ ") == "XYZ"
    s, _ = svc_with()
    out, answers = [], iter(["http://x/cb?code=C0DE", "1"])
    from accounts.security import TokenVault

    key = TokenVault.generate_key()
    settings = NS(ctrader_configured=True, ctrader_client_id="cid", ctrader_client_secret=NS(get_secret_value=lambda: "sec"), ctrader_redirect_uri="http://x/cb", public_base_url="http://x",
                  database_path=str(tmp_path / "d.db"), app_encryption_key=NS(get_secret_value=lambda: key))
    import main

    orig = main._ctrader_service
    main._ctrader_service = lambda st: s
    try:
        assert asyncio.run(ctrader_token_wizard(settings, ask=lambda p: next(answers), out=out.append)) == 0
    finally:
        main._ctrader_service = orig
    text = "\n".join(out)
    assert "DATA_BROKER=ctrader" in text and "CTRADER_DATA_ACCOUNT_ID=" in text and "valid-token" not in text  # token itself is never printed
    assert (tmp_path / "ctrader_feed_tokens.enc").exists()


# ---------------------------------------------------------------- web OAuth flow
@pytest.fixture()
def web(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "w.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=2), loop).result()
    s, srv = svc_with()
    repo.create_user("admin@x.com", "Admin", "superadmin", None, None, password_hash=hash_password(PW), status="active")
    app = create_app(repo, vault, Bridge(loop), orch, path, live_armed=False, ctrader=s)
    yield app, repo, orch, users, s
    loop.call_soon_threadsafe(loop.stop)


def login(app, email):
    c = app.test_client()
    assert c.post("/api/login", json={"email": email, "password": PW}).status_code == 200
    return c, {"X-CSRF-Token": c.get("/api/me").json["csrf"]}


def state_from(url):
    return dict(p.split("=") for p in url.split("?")[1].split("&"))["state"]


def test_connect_flow_end_to_end(web):
    app, repo, orch, users, s = web
    c, h = login(app, "u0@x.com")
    url = c.post("/api/me/ctrader/start", json={}, headers=h).json["url"]
    st = state_from(url)
    anon = app.test_client()  # the callback arrives WITHOUT the session cookie (cross-site redirect)
    r = anon.get(f"/api/ctrader/callback?code=GOODCODE&state={st}")
    assert r.status_code == 302 and r.headers["Location"].endswith("#/connect-ctrader/choose")
    accts = c.get("/api/me/ctrader/accounts").json
    assert not accts["expired"] and {a["account_id"] for a in accts["accounts"]} == {"4242", "4243"}
    assert "valid-token" not in json.dumps(accts)  # tokens never reach the browser
    # another signed-in user sees nothing of it
    c1, h1 = login(app, "u1@x.com")
    assert c1.get("/api/me/ctrader/accounts").json["expired"]
    assert c1.put("/api/me/broker", json={"broker": "ctrader", "account_id": "4242"}, headers=h1).status_code == 409
    # choose the demo account
    r = c.put("/api/me/broker", json={"broker": "ctrader", "account_id": "4242"}, headers=h)
    assert r.status_code == 200, r.json
    b = r.json["broker"]
    assert b["broker"] == "ctrader" and b["env"] == "practice" and b["oanda_account_id"] == "4242" and "token" not in json.dumps(b).lower().replace("token_enc", "")
    stored = repo.get_broker(users[0], include_token=True)
    assert "valid-token" not in json.dumps({k: v for k, v in stored.items() if k != "token_enc"}) and stored["broker"] == "ctrader"
    assert c.get("/api/me/ctrader/accounts").json["expired"]  # pending login is consumed


def test_state_is_single_use_and_unknown_states_are_refused(web):
    app, *_ = web
    c, h = login(app, "u0@x.com")
    st = state_from(c.post("/api/me/ctrader/start", json={}, headers=h).json["url"])
    anon = app.test_client()
    assert anon.get("/api/ctrader/callback?code=X&state=forged").headers["Location"].endswith("/expired")
    assert anon.get(f"/api/ctrader/callback?code=X&state={st}").headers["Location"].endswith("/choose")
    assert anon.get(f"/api/ctrader/callback?code=X&state={st}").headers["Location"].endswith("/expired")  # replay
    assert anon.get("/api/ctrader/callback").headers["Location"].endswith("/expired")


def test_live_account_needs_the_live_gates_and_other_choices_are_refused(web):
    app, repo, orch, users, s = web
    c, h = login(app, "u0@x.com")
    st = state_from(c.post("/api/me/ctrader/start", json={}, headers=h).json["url"])
    app.test_client().get(f"/api/ctrader/callback?code=X&state={st}")
    assert c.put("/api/me/broker", json={"broker": "ctrader", "account_id": "999"}, headers=h).status_code == 422  # not in the offered list
    assert c.put("/api/me/broker", json={"broker": "ctrader", "account_id": "4243"}, headers=h).status_code == 403  # live not armed on this system


def test_unconfigured_system_and_unknown_broker(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "w2.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1), loop).result()
    app = create_app(repo, vault, Bridge(loop), orch, path)
    c, h = login(app, "u0@x.com")
    assert c.get("/api/ctrader/status").json == {"available": False}
    assert c.post("/api/me/ctrader/start", json={}, headers=h).status_code == 503
    assert c.put("/api/me/broker", json={"broker": "ftx", "account_id": "1"}, headers=h).status_code == 422
    loop.call_soon_threadsafe(loop.stop)


def test_pending_login_expires(web, monkeypatch):
    app, *_ = web
    import web.app as w

    c, h = login(app, "u0@x.com")
    st = state_from(c.post("/api/me/ctrader/start", json={}, headers=h).json["url"])
    app.test_client().get(f"/api/ctrader/callback?code=X&state={st}")
    real = w.time.time
    monkeypatch.setattr(w.time, "time", lambda: real() + 700)
    assert c.get("/api/me/ctrader/accounts").json["expired"]


def test_cli_login_state_shows_the_code_as_plain_text(web):
    app, *_ = web
    r = app.test_client().get("/api/ctrader/callback?code=abc123XYZ&state=cli")
    assert r.status_code == 200 and r.mimetype == "text/plain" and "abc123XYZ" in r.get_data(as_text=True)
    bad = app.test_client().get("/api/ctrader/callback?code=<script>alert(1)</script>&state=cli")
    assert "<script>" not in bad.get_data(as_text=True)
