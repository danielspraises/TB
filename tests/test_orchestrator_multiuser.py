import asyncio

from accounts.settings_models import SystemSettings, UserSettings
from agent.tools import MARKET_TOOLS, READ_ONLY_TOOLS, proposal_tools
from tests.mu import FakeClaude, build


def run(coro):
    return asyncio.run(coro)


def only_eurusd(repo):
    repo.set_system_settings(SystemSettings(enabled_pairs=["EUR_USD"]))


def test_one_shared_analysis_and_every_user_gets_their_own_order(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"))
        only_eurusd(repo)
        await orch.run_cycle()
        assert claude.calls == 1  # one LLM call regardless of the number of users
        for uid in users:
            assert len(brokers[uid].orders) == 1
            o = brokers[uid].orders[0]
            assert o["sl"] is not None and o["tp"] is not None # mandatory bracket
        assert brokers[users[0]].orders[0]["cid"] != brokers[users[1]].orders[0]["cid"]  # user id is part of the idempotency key
        assert len(await db.for_user(users[0]).open_trades()) == 1
        assert await db.for_user(users[0]).open_trades() != await db.for_user(users[1]).open_trades()  # separate rows

    run(go())


def test_position_size_follows_each_users_own_risk_and_equity(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"), equities=[10_000.0, 10_000.0])
        only_eurusd(repo)
        repo.set_user_settings(users[1], UserSettings(risk_pct=0.1))
        await orch.run_cycle()
        a, b = abs(brokers[users[0]].orders[0]["units"]), abs(brokers[users[1]].orders[0]["units"])
        assert b < a and abs(a / b - 5) < 0.6  # 0.5% vs 0.1% risk

    run(go())


def test_user_cannot_loosen_beyond_system_caps_even_if_db_is_tampered(tmp_path):
    async def go():
        orch, repo, db, *_ = await build(str(tmp_path / "t.db"), n_users=1)
        repo.set_system_settings(SystemSettings(risk_pct_cap=0.3, enabled_pairs=["EUR_USD"]))
        uid = repo.list_users()[0]["id"]
        with repo._conn() as c:  # bypass validation on purpose
            c.execute("INSERT INTO user_settings (user_id, value) VALUES (?, ?)", (uid, '{"risk_pct": 1.9, "max_open_positions": 9, "min_confidence": 0.1}'))
        lim = await orch.limits_for(uid, await orch.system_settings())
        assert lim.max_risk_pct == 0.3 and lim.max_open_positions == 3 and lim.min_confidence == 0.70

    run(go())


def test_one_users_broker_failure_does_not_affect_others(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"))
        only_eurusd(repo)
        brokers[users[1]].fail_orders = True
        await orch.run_cycle()
        assert len(brokers[users[0]].orders) == 1 and brokers[users[1]].orders == []
        assert len(await db.for_user(users[0]).open_trades()) == 1 and await db.for_user(users[1]).open_trades() == []

    run(go())


def test_user_pause_only_stops_that_user(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"))
        only_eurusd(repo)
        await orch.pause_user(users[0])
        await orch.run_cycle()
        assert brokers[users[0]].orders == [] and len(brokers[users[1]].orders) == 1
        await orch.resume_user(users[0])
        assert not (await orch.control_for(users[0])).is_paused(orch.clock())

    run(go())


def test_system_kill_flattens_everyone_and_blocks_new_trades(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"))
        only_eurusd(repo)
        await orch.run_cycle()
        assert all(len(b.trades) == 1 for b in brokers.values())
        await orch.kill_all("test")
        assert all(b.trades == [] for b in brokers.values())
        calls = claude.calls
        await orch.run_cycle(force=True)
        assert claude.calls == calls and all(len(b.orders) == 1 for b in brokers.values())  # nothing new, no LLM spend
        msg = await orch.resume_user(users[0])
        assert "administrator" in msg.lower()
        await orch.reset_system_kill()

    run(go())


def test_live_accounts_are_skipped_unless_armed_and_allowed(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, vault = await build(str(tmp_path / "t.db"))
        only_eurusd(repo)
        tok = "token-0-" + "x" * 20
        repo.upsert_broker(users[0], "live", "001-001-1234567-001", vault.encrypt(tok), "USD")
        await orch.run_cycle()
        assert brokers[users[0]].orders == [] and len(brokers[users[1]].orders) == 1
        assert repo.get_broker(users[0])["status"] == "blocked"

    run(go())


def test_disabled_user_and_unconnected_user_are_not_traded(tmp_path):
    async def go():
        orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"), n_users=2)
        only_eurusd(repo)
        repo.set_status(users[0], "disabled")
        await orch.run_cycle()
        assert brokers[users[0]].orders == [] and len(brokers[users[1]].orders) == 1
        repo.delete_broker(users[1])
        before = claude.calls
        await orch.run_cycle(force=True)
        assert claude.calls == before  # nobody to trade for: no LLM call

    run(go())


def test_claude_never_gets_an_account_tool():
    names = {t["name"] for t in proposal_tools()}
    assert "get_account_summary" not in names and names - {"submit_trade_proposal"} == {t["name"] for t in MARKET_TOOLS}
    assert "get_account_summary" in {t["name"] for t in READ_ONLY_TOOLS}  # still there for the user's own chat
