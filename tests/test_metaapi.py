import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest

from accounts.security import hash_password
from brokers.base import BrokerError
from brokers.factory import make_broker_factory
from brokers.metaapi_adapter import MetaApiAdapter, SdkSession
from brokers.metaapi_service import MetaApiService
from tests.mu import build
from web.app import create_app
from web.bridge import Bridge

NOW = datetime(2025, 3, 5, 10, 0, 30, tzinfo=timezone.utc)
PW = "correct horse battery"


class TradeError(Exception):
    string_code = "TRADE_RETCODE_NO_MONEY"


class FakeConn:
    def __init__(self, srv):
        self.s = srv

    async def connect(self): pass
    async def wait_synchronized(self): pass
    async def close(self): self.s.closed += 1

    async def get_symbols(self): return ["EURUSD.r", "EURUSD", "USDJPY", "GBPUSD"]

    async def get_symbol_specification(self, sym): return {"digits": 3 if "JPY" in sym else 5, "minVolume": 0.01, "maxVolume": 50, "volumeStep": 0.01}

    async def get_symbol_price(self, sym): return {"bid": 1.1001, "ask": 1.1003, "time": NOW} if "EUR" in sym else {"bid": 150.10, "ask": 150.12, "time": NOW}

    async def get_account_information(self): return {"balance": 10000.0, "equity": 10012.5, "margin": 50.0, "currency": "USD"}

    async def get_positions(self):
        if self.s.drop_next:
            self.s.drop_next = False
            raise ConnectionError("blip")
        return list(self.s.positions)

    async def _order(self, side, sym, lots, sl, tp, opts):
        if self.s.fail:
            raise TradeError("no money")
        self.s.orders.append((side, sym, lots, sl, tp, opts))
        self.s.n += 1
        pos = {"id": str(self.s.n), "symbol": sym, "type": f"POSITION_TYPE_{side}", "volume": lots, "openPrice": 1.1003, "currentPrice": 1.1005, "stopLoss": 0 if self.s.strip_sl else sl, "takeProfit": tp,
               "clientId": opts["clientId"], "profit": 4.0, "swap": -0.1, "commission": -0.2, "time": NOW}
        self.s.positions.append(pos)
        return {"orderId": "o", "positionId": pos["id"], "stringCode": "TRADE_RETCODE_DONE"}

    async def create_market_buy_order(self, sym, lots, sl, tp, opts): return await self._order("BUY", sym, lots, sl, tp, opts)
    async def create_market_sell_order(self, sym, lots, sl, tp, opts): return await self._order("SELL", sym, lots, sl, tp, opts)

    async def modify_position(self, pid, sl, tp):
        if self.s.modify_fails:
            raise TradeError("bad stops")
        for p in self.s.positions:
            if p["id"] == pid:
                p["stopLoss"], p["takeProfit"] = sl, tp
        self.s.modified.append((pid, sl, tp))

    async def close_position(self, pid):
        self.s.positions = [p for p in self.s.positions if p["id"] != pid]
        self.s.closed_ids.append(pid)


class FakeAccount:
    def __init__(self, srv, aid="acc-1"):
        self.s, self.id, self.state = srv, aid, "DEPLOYED"

    async def deploy(self): self.s.deployed += 1
    async def wait_connected(self):
        if self.s.bad_login:
            raise RuntimeError("E_AUTH password=hunter2")
    def get_rpc_connection(self): return FakeConn(self.s)
    async def remove(self): self.s.removed.append(self.id)

    async def get_historical_candles(self, sym, tf, start, limit):
        base = datetime(2025, 3, 5, 8, 0, tzinfo=timezone.utc)
        return [{"time": base + timedelta(hours=i), "open": 1.1, "high": 1.102, "low": 1.099, "close": 1.101, "tickVolume": 10 + i} for i in (2, 0, 1)]  # unsorted


class FakeSDK:
    def __init__(self):
        self.positions, self.orders, self.modified, self.closed_ids, self.removed = [], [], [], [], []
        self.n, self.closed, self.deployed = 100, 0, 0
        self.fail = self.strip_sl = self.modify_fails = self.drop_next = self.bad_login = False
        self.created: list = []
        outer = self

        class AccApi:
            async def get_account(self, aid): return FakeAccount(outer, aid)

            async def create_account(self, spec):
                outer.created.append(spec)
                return FakeAccount(outer, "acc-new")

        self.metatrader_account_api = AccApi()


def make(sdk=None, env="practice", live_armed=False):
    sdk = sdk or FakeSDK()
    return MetaApiAdapter("tok", "acc-1", env=env, live_armed=live_armed, session=SdkSession("tok", "acc-1", sdk), clock=lambda: NOW), sdk


def run(c): return asyncio.run(c)


def test_live_needs_arming():
    with pytest.raises(BrokerError):
        make(env="live")
    make(env="live", live_armed=True)


def test_data_summary_and_symbols():
    async def go():
        ad, sdk = make()
        df = await ad.get_candles("EUR_USD", "H1", 10)
        assert list(df["time"]) == sorted(df["time"]) and len(df) == 3 and list(df["complete"]) == [True, True, False]  # the 10:00 bar is still forming
    run(go())


def test_pricing_and_account():
    async def go():
        ad, _ = make()
        q = await ad.get_pricing(["EUR_USD", "USD_JPY"])
        assert q["EUR_USD"].ask == 1.1003 and q["USD_JPY"].bid == 150.10
        s = await ad.get_account_summary()
        assert s.balance == 10000 and s.equity == 10012.5 and s.unrealized_pnl == 12.5 and s.currency == "USD"
        with pytest.raises(BrokerError):
            await ad.get_pricing(["AUD_NZD"])
    run(go())


def test_order_is_bracketed_idempotent_and_in_lots():
    async def go():
        ad, sdk = make()
        r = await ad.place_market_order_with_sl_tp("EUR_USD", 10000, 1.0990, 1.1060, "fx-1")
        side, sym, lots, sl, tp, opts = sdk.orders[0]
        assert (side, sym, lots, sl, tp, opts["clientId"]) == ("BUY", "EURUSD", 0.1, 1.099, 1.106, "fx-1")  # plain symbol beats EURUSD.r
        assert r.units == 10000 and r.fill_price == 1.1003 and not r.duplicate
        again = await ad.place_market_order_with_sl_tp("EUR_USD", 10000, 1.0990, 1.1060, "fx-1")
        assert again.duplicate and again.trade_id == r.trade_id and len(sdk.orders) == 1
        s = await ad.place_market_order_with_sl_tp("USD_JPY", -2000, 150.6, 149.5, "fx-2")
        assert sdk.orders[1][:3] == ("SELL", "USDJPY", 0.02) and s.units == -2000
    run(go())


def test_never_naked_or_malformed():
    async def go():
        ad, sdk = make()
        for inst, u, sl, tp in [("EUR_USD", 0, 1.09, 1.11), ("EUR_USD", 10.5, 1.09, 1.11), ("EUR_USD", 1000, None, 1.11), ("EUR_USD", 1000, 1.09, 0), ("EUR_USD", 1000, 1.12, 1.11), ("EUR_USD", -1000, 1.09, 1.11),
                                ("EUR_USD", 1000, 1.1010, 1.12), ("EUR_USD", 1000, 1.09, 1.1001), ("EUR_USD", 500, 1.09, 1.12), ("AUD_NZD", 1000, 1.09, 1.12)]:
            with pytest.raises(BrokerError):
                await ad.place_market_order_with_sl_tp(inst, u, sl, tp, "fx-x")
        with pytest.raises(BrokerError):
            await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "")
        assert sdk.orders == []
    run(go())


def test_rejection_error_never_leaks_payload():
    async def go():
        ad, sdk = make()
        sdk.fail = True
        with pytest.raises(BrokerError, match="TRADE_RETCODE_NO_MONEY"):
            await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.099, 1.106, "fx-r")
        assert sdk.positions == []
    run(go())


def test_missing_stop_is_attached_or_position_closed():
    async def go():
        ad, sdk = make()
        sdk.strip_sl = True
        r = await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.099, 1.106, "fx-s1")
        assert sdk.modified and sdk.positions[0]["stopLoss"] == 1.099 and r.trade_id
        ad2, sdk2 = make()
        sdk2.strip_sl = sdk2.modify_fails = True
        with pytest.raises(BrokerError, match="closed for safety"):
            await ad2.place_market_order_with_sl_tp("EUR_USD", 1000, 1.099, 1.106, "fx-s2")
        assert sdk2.positions == [] and sdk2.closed_ids
    run(go())


def test_trades_modify_close():
    async def go():
        ad, sdk = make()
        await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.099, 1.106, "fx-t")
        t = (await ad.get_open_trades())[0]
        assert t.units == 1000 and t.instrument == "EUR_USD" and t.stop_loss == 1.099 and t.client_id == "fx-t" and t.unrealized_pnl == 4.0
        await ad.modify_trade_sl(t.trade_id, 1.0995)
        assert sdk.positions[0]["stopLoss"] == 1.0995 and sdk.positions[0]["takeProfit"] == 1.106  # target kept
        res = await ad.close_trade(t.trade_id)
        assert res.close_price == 1.1005 and res.realized_pnl == pytest.approx(3.7) and sdk.positions == []
        with pytest.raises(BrokerError):
            await ad.close_trade("999")
        await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.099, 1.106, "fx-a")
        await ad.place_market_order_with_sl_tp("USD_JPY", 1000, 149.5, 151.5, "fx-b")
        assert len(await ad.close_all_trades()) == 2 and sdk.positions == []
    run(go())


def test_reconnects_after_a_dropped_connection():
    async def go():
        ad, sdk = make()
        await ad.get_open_trades()
        sdk.drop_next = True
        await ad.get_open_trades()  # first attempt fails, reopened, second succeeds
        assert sdk.closed == 1
    run(go())


# ---------------------------------------------------------------- service + web
def test_service_provision_and_cleanup():
    async def go():
        sdk = FakeSDK()
        s = MetaApiService("tok", sdk)
        assert await s.provision("n", "123456", "pw", "Broker-Demo", "mt5") == "acc-new"
        assert sdk.created[0]["platform"] == "mt5" and sdk.created[0]["type"] == "cloud-g2"
        sdk.bad_login = True
        with pytest.raises(BrokerError) as e:
            await s.provision("n", "123456", "hunter2", "Broker-Demo", "mt5")
        assert "hunter2" not in str(e.value) and sdk.removed == ["acc-new"]  # failed account is removed; password not echoed
        with pytest.raises(BrokerError):
            await s.provision("n", "1", "p", "s", "mt9")
    run(go())


def test_factory_builds_metaapi():
    s = MetaApiService("tok", FakeSDK())
    assert make_broker_factory(False, None, s)("metaapi", "practice", "acc-1", "metaapi").__class__.__name__ == "MetaApiAdapter"
    with pytest.raises(BrokerError):
        make_broker_factory(False, None, None)("metaapi", "practice", "acc-1", "x")


@pytest.fixture()
def web(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "w.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1), loop).result()
    sdk = FakeSDK()
    svc = MetaApiService("tok", sdk)
    # route verification through the orchestrator's fake factory
    app = create_app(repo, vault, Bridge(loop), orch, path, metaapi=svc)
    yield app, repo, sdk, users
    loop.call_soon_threadsafe(loop.stop)


def login(app):
    c = app.test_client()
    assert c.post("/api/login", json={"email": "u0@x.com", "password": PW}).status_code == 200
    return c, {"X-CSRF-Token": c.get("/api/me").json["csrf"]}


BODY = {"broker": "metaapi", "env": "practice", "platform": "mt5", "login": "51234567", "server": "Broker-Demo", "password": "s3cret!pw"}


def test_web_connect_stores_only_the_account_id_and_removes_on_disconnect(web):
    app, repo, sdk, users = web
    c, h = login(app)
    r = c.put("/api/me/broker", json=BODY, headers=h)
    assert r.status_code == 200, r.json
    row = repo.get_broker(users[0], include_token=True)
    assert row["broker"] == "metaapi" and row["oanda_account_id"] == "acc-new" and "s3cret" not in str(row)
    assert c.get("/api/me").json["metaapi_available"] is True
    assert c.delete("/api/me/broker", json={}, headers=h).status_code == 200
    assert sdk.removed == ["acc-new"]  # billing stops when the user disconnects


def test_web_validation_live_gate_and_failed_login(web):
    app, repo, sdk, users = web
    c, h = login(app)
    for patch in ({"login": "abc"}, {"server": ""}, {"password": ""}, {"platform": "mt9"}, {"env": "moon"}, {"server": "a;b"}):
        assert c.put("/api/me/broker", json={**BODY, **patch}, headers=h).status_code == 422
    assert c.put("/api/me/broker", json={**BODY, "env": "live"}, headers=h).status_code == 403
    sdk.bad_login = True
    r = c.put("/api/me/broker", json=BODY, headers=h)
    assert r.status_code == 422 and "hunter2" not in str(r.json) and "s3cret" not in str(r.json)
    assert sdk.created and repo.get_broker(users[0])["broker"] != "metaapi"


def test_metaapi_price_feed_and_wizard():
    from types import SimpleNamespace as NS
    from brokers.factory import EncryptedFile, build_market_feed
    import main

    svc = MetaApiService("tok", FakeSDK())
    cfg = NS(data_broker="metaapi", metaapi_data_account_id="", metaapi_data_env="practice")
    with pytest.raises(BrokerError, match="--metaapi-feed"):
        build_market_feed(cfg, None, None, None, False, svc)
    with pytest.raises(BrokerError, match="METAAPI_TOKEN"):
        build_market_feed(cfg, None, None, None, False, None)
    cfg.metaapi_data_account_id = "acc-1"
    assert build_market_feed(cfg, None, None, None, False, svc).__class__.__name__ == "MetaApiAdapter"

    out, answers = [], iter(["mt5", "51234567", "Exness-MT5Trial"])
    settings = NS(metaapi_token=NS(get_secret_value=lambda: "tok"))
    orig = main._metaapi_service
    main._metaapi_service = lambda st: svc
    try:
        assert asyncio.run(main.metaapi_feed_wizard(settings, ask=lambda p: next(answers), ask_secret=lambda p: "pw", out=out.append)) == 0
        text = "\n".join(out)
        assert "DATA_BROKER=metaapi" in text and "METAAPI_DATA_ACCOUNT_ID=acc-new" in text and "pw" not in text.split("Linked")[1]
        svc._sdk.bad_login = True
        out.clear()
        answers = iter(["mt5", "51234567", "Exness-MT5Trial"])
        assert asyncio.run(main.metaapi_feed_wizard(settings, ask=lambda p: next(answers), ask_secret=lambda p: "hunter2", out=out.append)) == 1
        assert "hunter2" not in "\n".join(out)
    finally:
        main._metaapi_service = orig
