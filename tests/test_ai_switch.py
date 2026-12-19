import asyncio
import threading
from datetime import datetime, timezone

import pytest

from accounts.repo import AccountsRepo
from accounts.security import hash_password
from accounts.settings_models import SystemSettings
from agent.router import AIRouter
from agent.schemas import MarketSnapshot, TimeframeFeatures, TradeProposal
from agent.test_ai import TestAI, rule_based_proposal
from tests.mu import FakeClaude, build
from web.app import create_app
from web.bridge import Bridge

T = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def feats(**kw):
    base = dict(timeframe="H1", candle_time=T, close=1.1010, ema_20=1.1000, ema_50=1.0950, ema_200=1.0800, adx_14=28.0, rsi_14=58.0, macd=0.0, macd_signal=0.0, macd_hist=0.0,
                atr_14=0.0008, bb_upper=1.11, bb_mid=1.10, bb_lower=1.09, swing_high=1.12, swing_low=1.08, dist_resistance_atr=5.0, dist_support_atr=5.0, regime="TRENDING_UP")
    base.update(kw)
    return TimeframeFeatures(**base)


def snap(bias="BULLISH", **kw):
    return MarketSnapshot(instrument="EUR_USD", as_of=T, quote_time=T, bid=1.1009, ask=1.1011, spread_pips=0.8, regime=kw.get("regime", "TRENDING_UP"), htf_bias=bias, timeframes={"H1": feats(**kw)})


class Recorder:
    """Stands in for ClaudeClient and counts what a paid call would have been."""

    built = 0

    def __init__(self, **kw):
        Recorder.built += 1
        self.kw = kw
        self.calls = 0

    async def propose_trade(self, snapshot, executor):
        self.calls += 1
        return await FakeClaude().propose_trade(snapshot, executor)

    async def chat(self, *a):
        self.calls += 1

    async def format_alert(self, kind, data):
        self.calls += 1
        return "llm"

    async def summarize_status(self, data):
        self.calls += 1
        return "llm"


def test_rules_go_long_short_or_hold():
    p = rule_based_proposal(snap())
    assert p.action == "OPEN_LONG" and p.confidence >= 0.70 and TradeProposal.model_validate(p.model_dump())
    short = rule_based_proposal(snap("BEARISH", regime="TRENDING_DOWN", close=1.0700, ema_20=1.0750, ema_50=1.0850, ema_200=1.1000, rsi_14=42.0))
    assert short.action == "OPEN_SHORT"
    assert rule_based_proposal(snap("NEUTRAL")).action == "HOLD"  # no H4 agreement
    assert rule_based_proposal(snap(adx_14=12.0)).action == "HOLD"  # weak trend
    assert rule_based_proposal(snap(rsi_14=82.0)).action == "HOLD"  # overbought
    assert rule_based_proposal(snap(ema_200=None)).action == "HOLD"  # not enough data


def test_test_ai_hold_mode_and_chat():
    async def go():
        ai = TestAI("hold")
        r = await ai.propose_trade(snap())
        assert r.ok and r.proposal.action == "HOLD" and r.audit["model"] == "test-ai:hold"
        assert "not calling Claude" in (await ai.chat("hi", [])).text

    run(go())


def test_router_switches_live_without_restart_and_never_calls_claude_in_test_modes(tmp_path):
    async def go():
        repo = AccountsRepo(str(tmp_path / "r.db"))
        Recorder.built = 0
        router = AIRouter(repo.get_system_settings, "sk-test", claude_factory=Recorder)
        repo.set_system_settings(SystemSettings(ai_mode="test_hold"))
        assert (await router.propose_trade(snap(), None)).audit["model"] == "test-ai:hold"
        repo.set_system_settings(SystemSettings(ai_mode="test_rules"))
        assert (await router.propose_trade(snap(), None)).proposal.action == "OPEN_LONG"
        assert "OPENED" in await router.format_alert("TRADE_OPENED", {"side": "LONG", "instrument": "EUR_USD", "units": 1, "entry": 1})
        assert Recorder.built == 0  # no paid client was even created
        repo.set_system_settings(SystemSettings(ai_mode="claude", claude_model_analysis="claude-haiku-5-5"))
        r = await router.propose_trade(snap(), None)
        assert Recorder.built == 1 and r.proposal.action == "OPEN_LONG"
        assert router._claude.model_analysis == "claude-haiku-5-5"
        repo.set_system_settings(SystemSettings(ai_mode="claude", claude_model_analysis="claude-sonnet-5-5"))
        await router.propose_trade(snap(), None)
        assert router._claude.model_analysis == "claude-sonnet-5-5" and Recorder.built == 1  # models change live
        calls = router._claude.calls
        repo.set_system_settings(SystemSettings(ai_mode="test_hold"))  # back to free
        await router.propose_trade(snap(), None)
        assert router._claude.calls == calls

    run(go())


def test_claude_mode_without_a_key_holds_instead_of_crashing(tmp_path):
    async def go():
        repo = AccountsRepo(str(tmp_path / "k.db"))
        router = AIRouter(repo.get_system_settings, "", claude_factory=Recorder)
        repo.set_system_settings(SystemSettings(ai_mode="claude"))
        r = await router.propose_trade(snap(), None)
        assert not r.ok and r.proposal.action == "HOLD" and "ANTHROPIC_API_KEY" in r.audit["error"]
        assert "no API key" in (await router.chat("hi", [], None)).text
        assert "OPENED" in await router.format_alert("TRADE_OPENED", {"side": "LONG", "instrument": "EUR_USD", "units": 1, "entry": 1})

    run(go())


def test_default_is_free_and_live_needs_real_claude(tmp_path):
    assert SystemSettings().ai_mode == "test_rules"

    async def go():
        orch, repo, db, claude, users, brokers, vault = await build(str(tmp_path / "t.db"), live_armed=True)
        repo.set_system_settings(SystemSettings(enabled_pairs=["EUR_USD"], allow_live=True, ai_mode="test_rules"))
        tok = "token-0-" + "x" * 20
        repo.upsert_broker(users[0], "live", "001-001-1234567-001", vault.encrypt(tok), "USD")
        await orch.run_cycle()
        assert brokers[users[0]].orders == [] and repo.get_broker(users[0])["status"] == "blocked"  # live + test AI: refused
        assert len(brokers[users[1]].orders) == 1  # practice accounts still trade
        repo.set_system_settings(SystemSettings(enabled_pairs=["EUR_USD"], allow_live=True, ai_mode="claude"))
        await orch.run_cycle(force=True)
        assert len(brokers[users[0]].orders) == 1  # with Claude mode and all switches on, live is allowed

    run(go())


@pytest.fixture()
def web(tmp_path):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    path = str(tmp_path / "w.db")
    orch, repo, db, claude, users, brokers, vault = asyncio.run_coroutine_threadsafe(build(path, n_users=1, live_armed=True), loop).result()
    repo.create_user("admin@x.com", "Admin", "superadmin", None, None, password_hash=hash_password("correct horse battery"), status="active")
    yield path, repo, orch, vault, loop
    loop.call_soon_threadsafe(loop.stop)


def login(app, email):
    c = app.test_client()
    assert c.post("/api/login", json={"email": email, "password": "correct horse battery"}).status_code == 200
    return c, {"X-CSRF-Token": c.get("/api/me").json["csrf"]}


def test_admin_can_switch_mode_and_rules_are_enforced(web):
    path, repo, orch, vault, loop = web
    no_key = create_app(repo, vault, Bridge(loop), orch, path, live_armed=True, claude_key_configured=False)
    c, h = login(no_key, "admin@x.com")
    assert c.get("/api/admin/settings").json["settings"]["ai_mode"] == "test_rules"
    assert c.put("/api/admin/settings", json={"ai_mode": "claude"}, headers=h).status_code == 422  # no key on the server
    assert c.put("/api/admin/settings", json={"ai_mode": "nonsense"}, headers=h).status_code == 422
    assert c.put("/api/admin/settings", json={"ai_mode": "test_hold"}, headers=h).status_code == 200
    assert repo.get_system_settings().ai_mode == "test_hold"
    assert c.put("/api/admin/settings", json={"allow_live": True, "confirm_live": "YES_I_UNDERSTAND"}, headers=h).status_code == 422  # not in Claude mode

    keyed = create_app(repo, vault, Bridge(loop), orch, path, live_armed=True, claude_key_configured=True)
    c, h = login(keyed, "admin@x.com")
    assert c.put("/api/admin/settings", json={"ai_mode": "claude"}, headers=h).json["changed"] == ["ai_mode"]
    assert any("ai_mode" in a["detail"] for a in c.get("/api/admin/audit").json["entries"])  # switches are audited
    uc, uh = login(keyed, "u0@x.com")
    assert uc.get("/api/me").json["ai_mode"] == "claude" and uc.get("/api/me/summary").json["ai_mode"] == "claude"
    assert c.get("/api/admin/overview").json["claude_key_configured"] is True


def test_live_connection_blocked_while_in_test_mode(web):
    path, repo, orch, vault, loop = web
    repo.set_system_settings(SystemSettings(allow_live=True, ai_mode="test_rules"))
    app = create_app(repo, vault, Bridge(loop), orch, path, live_armed=True, claude_key_configured=True)
    c, h = login(app, "u0@x.com")
    assert c.get("/api/me").json["live_available"] is False
    body = {"env": "live", "account_id": "101-001-7654321-001", "token": "good-" + "t" * 30, "acknowledge": "YES_I_UNDERSTAND"}
    assert c.put("/api/me/broker", json=body, headers=h).status_code == 403
