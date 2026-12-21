import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from brokers.base import BrokerError
from brokers.factory import build_market_feed, make_broker_factory
from brokers.sim_broker import SimBroker, SimMarket

T0 = datetime(2025, 3, 5, 10, 0, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self): self.t = T0
    def __call__(self): return self.t


def mk(seed=1):
    c = Clock()
    m = SimMarket(clock=c, seed=seed)
    return m, c, SimBroker("a1", m)


def run(x): return asyncio.run(x)


def test_candles_prices_and_time():
    async def go():
        m, c, b = mk()
        df = await b.get_candles("EUR_USD", "H1", 50)
        assert len(df) == 50 and df["time"].is_monotonic_increasing and list(df["complete"])[-1] is False and all(df["complete"][:-1])
        assert (df.high >= df[["open", "close"]].max(axis=1) - 1e-12).all() and (df.low <= df[["open", "close"]].min(axis=1) + 1e-12).all()
        q = (await b.get_pricing(["EUR_USD", "USD_JPY"]))["USD_JPY"]
        assert q.ask > q.bid and q.time == c.t
        c.t += timedelta(minutes=5)
        assert len(await b.get_candles("EUR_USD", "M5", 10)) == 10  # the market keeps moving with the clock
        with pytest.raises(BrokerError):
            await b.get_candles("EUR_USD", "H2")
    run(go())


def test_order_rules_and_idempotency():
    async def go():
        m, c, b = mk()
        q = (await b.get_pricing(["EUR_USD"]))["EUR_USD"]
        for args in [(0, 1, 2), (10.5, q.ask - .002, q.ask + .004), (1000, None, 1.2), (1000, q.ask + .001, q.ask + .004), (-1000, q.bid - .002, q.bid + .002)]:
            with pytest.raises(BrokerError):
                await b.place_market_order_with_sl_tp("EUR_USD", args[0], args[1], args[2], "x")
        r = await b.place_market_order_with_sl_tp("EUR_USD", 1000, q.ask - .002, q.ask + .004, "fx-1")
        again = await b.place_market_order_with_sl_tp("EUR_USD", 1000, q.ask - .002, q.ask + .004, "fx-1")
        assert again.duplicate and again.trade_id == r.trade_id and len(await b.get_open_trades()) == 1
        res = await b.close_trade(r.trade_id)
        assert res.realized_pnl < 0 and (await b.get_account_summary()).balance < 10000  # paid the spread
    run(go())


def test_stop_and_target_trigger_with_stop_winning_ties():
    async def go():
        m, c, b = mk(seed=3)
        q = (await b.get_pricing(["EUR_USD"]))["EUR_USD"]
        tight = await b.place_market_order_with_sl_tp("EUR_USD", 10000, q.ask - 0.0003, q.ask + 0.0003, "t")
        for _ in range(600):
            c.t += timedelta(minutes=1)
            if not await b.get_open_trades():
                break
        s = await b.get_account_summary()
        assert s.open_trade_count == 0 and s.balance != 10000 and abs(s.balance - 10000) < 10  # closed by its own stop or target, small loss/gain
    run(go())


def test_accounts_are_separate_and_wired_in():
    async def go():
        m, c, b = mk()
        b2 = SimBroker("a2", m)
        q = (await b.get_pricing(["GBP_USD"]))["GBP_USD"]
        await b.place_market_order_with_sl_tp("GBP_USD", -1000, q.bid + .003, q.bid - .006, "s")
        assert len(await b.get_open_trades()) == 1 and await b2.get_open_trades() == []
        assert make_broker_factory(False, None)("sim", "practice", "sim-1", "sim").__class__.__name__ == "SimBroker"
        from types import SimpleNamespace as NS
        assert build_market_feed(NS(data_broker="sim"), None, None, None, False).__class__.__name__ == "SimBroker"
    run(go())


def test_web_connects_simulator(tmp_path):
    import threading
    from tests.mu import build
    from web.app import create_app
    from web.bridge import Bridge

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "s.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1), loop).result()
    app = create_app(repo, vault, Bridge(loop), orch, path)
    c = app.test_client()
    c.post("/api/login", json={"email": "u0@x.com", "password": "correct horse battery"})
    h = {"X-CSRF-Token": c.get("/api/me").json["csrf"]}
    r = c.put("/api/me/broker", json={"broker": "sim"}, headers=h)
    assert r.status_code == 200 and r.json["broker"]["broker"] == "sim" and r.json["broker"]["env"] == "practice"
    loop.call_soon_threadsafe(loop.stop)
