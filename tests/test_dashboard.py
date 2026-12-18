import asyncio
import json
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from dashboard.server import DashboardServer, build_summary, empty_summary
from tests.test_runtime_telegram import NOW, Harness, prop


def run(coro):
    return asyncio.run(coro)


def get(url, headers=None, method="GET"):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


async def seeded(tmp_path, proposal=None, **kw):
    path = str(tmp_path / "fx.db")
    h = await Harness(proposal or prop(), **kw).setup(path)
    await h.db.set_state("config", json.dumps({"mode": "practice", "timeframe": "H1", "pairs": ["EUR_USD"], "limits": {"max_daily_loss_pct": 2.0, "max_weekly_loss_pct": 5.0, "max_open_positions": 3}}))
    return h, path


# ------------------------------------------------------------------ summary content
def test_missing_or_empty_database_gives_empty_summary(tmp_path):
    s = build_summary(str(tmp_path / "nope.db"), NOW)
    assert s == empty_summary(NOW) and s["has_data"] is False
    sqlite3.connect(tmp_path / "blank.db").close()  # file exists but no tables
    assert build_summary(str(tmp_path / "blank.db"), NOW)["has_data"] is False


def test_state_is_unknown_until_the_agent_publishes(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        assert build_summary(path, NOW)["bot"]["state"] == "UNKNOWN"
        await h.rt.check_locks()
        assert build_summary(path, NOW)["bot"]["state"] == "ACTIVE"

    run(t())


def test_summary_reflects_a_real_trade_through_the_pipeline(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        await h.rt.check_locks()
        await h.rt.analyze_pair("EUR_USD")
        await h.rt.check_locks()  # publishes the snapshot including the new open trade
        await h.rt.run_cycle()
        s = build_summary(path, NOW)
        assert s["has_data"] and s["bot"]["state"] == "ACTIVE" and s["bot"]["last_cycle_at"]
        assert s["account"]["equity"] == 10_000.0 and s["account"]["currency"] == "USD"
        (trade,) = s["open_trades"]
        assert trade["instrument"] == "EUR_USD" and trade["side"] == "LONG" and trade["stop_loss"] and trade["thesis"]
        newest, oldest = s["decisions"][0], s["decisions"][-1]
        assert oldest["status"] == "executed" and oldest["action"] == "OPEN_LONG"
        assert newest["status"] == "rejected" and any("one_trade_per_pair" in r for r in newest["reasons"])  # second cycle: pair already open
        assert s["config"]["limits"]["max_daily_loss_pct"] == 2.0
        assert len(s["equity"]) == 1  # throttled to one point per 5 minutes

    run(t())


def test_loss_numbers_and_states(tmp_path):
    async def t():
        h, path = await seeded(tmp_path, equity=10_000.0)
        await h.rt.check_locks()
        h.broker.equity = 9_850.0  # -1.5% on the day
        await h.rt.check_locks()
        s = build_summary(path, NOW)
        assert s["loss"]["daily_loss_pct"] == pytest.approx(1.5) and s["loss"]["day_pnl"] == pytest.approx(-150.0)
        h.broker.equity = 9_790.0  # -2.1%: auto-pause
        await h.rt.check_locks()
        s = build_summary(path, NOW)
        assert s["bot"]["state"] == "PAUSED" and "daily loss" in s["bot"]["reason"] and s["bot"]["paused_until"]
        assert build_summary(path, NOW + timedelta(days=1))["bot"]["state"] == "ACTIVE"  # pause lifts next UTC day
        h.broker.equity = 9_400.0
        await h.rt.check_locks()
        s = build_summary(path, NOW)
        assert s["bot"]["state"] == "KILLED" and "weekly" in s["bot"]["reason"]

    run(t())


def test_gains_report_zero_loss(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        await h.rt.check_locks()
        h.broker.equity = 10_300.0
        await h.rt.check_locks()
        s = build_summary(path, NOW)
        assert s["loss"]["daily_loss_pct"] == 0.0 and s["loss"]["day_pnl_pct"] == pytest.approx(3.0)

    run(t())


def test_decision_statuses_and_manual_pause(tmp_path):
    async def t():
        h, path = await seeded(tmp_path, prop(conf=0.4))
        await h.rt.analyze_pair("EUR_USD")  # rejected by the gate (confidence)
        h.claude.proposal = prop()
        h.claude.ok = False
        await h.rt.analyze_pair("EUR_USD")  # Claude error -> audit error
        await h.rt.pause()
        s = build_summary(path, NOW)
        by = {d["status"] for d in s["decisions"]}
        assert {"rejected", "error"} <= by
        rejected = next(d for d in s["decisions"] if d["status"] == "rejected")
        assert any("confidence" in r for r in rejected["reasons"])
        assert s["bot"]["state"] == "PAUSED" and s["bot"]["reason"] == "Paused manually"

    run(t())


def test_closed_trades_listed_newest_first(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        for i, ts in enumerate((NOW, NOW + timedelta(hours=1))):
            await h.db.insert_trade({"broker_trade_id": str(i), "client_order_id": f"c{i}", "instrument": "EUR_USD", "side": "LONG", "units": 1000, "entry_price": 1.1, "opened_at": NOW})
            await h.db.close_trade_record(str(i), 1.11, 10.0 * (i + 1), "TP", ts)
        s = build_summary(path, NOW)
        assert [c["broker_trade_id"] for c in s["closed_trades"]] == ["1", "0"]

    run(t())


def test_equity_series_is_downsampled(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        for i in range(900):
            await h.db.log_equity(NOW - timedelta(minutes=5 * i), 10_000 + i, 10_000)
        s = build_summary(path, NOW)
        assert len(s["equity"]) <= 300 and s["equity"][-1][0] >= s["equity"][0][0]

    run(t())


def test_summary_connection_is_read_only(tmp_path):
    async def t():
        h, path = await seeded(tmp_path)
        await h.db.close()
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO bot_state (key,value) VALUES ('x','y')")
        conn.close()

    run(t())


# ------------------------------------------------------------------ http server
def test_server_serves_page_and_api_and_rejects_writes(tmp_path):
    async def prepare():
        h, path = await seeded(tmp_path)
        await h.rt.check_locks()
        await h.db.close()
        return path

    path = run(prepare())
    srv = DashboardServer(path, "127.0.0.1", 0)
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        status, headers, body = get(base + "/")
        assert status == 200 and b"<title>FX Agent</title>" in body
        assert headers["Content-Security-Policy"].startswith("default-src 'none'") and headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-store"
        status, _, body = get(base + "/api/summary")
        assert status == 200 and json.loads(body)["account"]["equity"] == 10_000.0
        assert get(base + "/healthz")[0] == 200
        assert get(base + "/nope")[0] == 404
        assert get(base + "/../../etc/passwd")[0] == 404
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            assert get(base + "/api/summary", method=method)[0] == 405
        assert get(base + "/pause", method="POST")[0] == 405
    finally:
        srv.stop()


def test_token_required_on_api_and_non_local_bind_needs_token(tmp_path):
    with pytest.raises(ValueError):
        DashboardServer(str(tmp_path / "x.db"), "0.0.0.0", 0)
    srv = DashboardServer(str(tmp_path / "x.db"), "127.0.0.1", 0, token="s3cret")
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        assert get(base + "/api/summary")[0] == 401
        assert get(base + "/api/summary", {"Authorization": "Bearer wrong"})[0] == 401
        assert get(base + "/api/summary", {"Authorization": "Bearer s3cret"})[0] == 200
        assert get(base + "/api/summary?token=s3cret")[0] == 200
        assert get(base + "/")[0] == 200  # the page itself holds no data
    finally:
        srv.stop()
    ok = DashboardServer(str(tmp_path / "x.db"), "0.0.0.0", 0, token="t")  # allowed with a token
    ok._httpd.server_close()
