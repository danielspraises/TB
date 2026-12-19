import asyncio
from datetime import timedelta

from accounts.security import hash_password, hash_token
from comms.telegram_bot import TelegramGateway
from tests.mu import build


def run(coro):
    return asyncio.run(coro)


async def setup(tmp_path):
    orch, repo, db, claude, users, brokers, _ = await build(str(tmp_path / "t.db"))
    admin = repo.create_user("admin@x.com", "Admin", "superadmin", None, None, password_hash=hash_password("correct horse battery"), status="active")
    gw = TelegramGateway("tok", orch, repo, db)
    return gw, orch, repo, users, admin, brokers


def test_unlinked_chats_are_ignored_except_link(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        for text in ("/status", "/flatten", "/kill", "hello bot", "/pause"):
            assert await gw.handle_text(999, text) is None
        assert "link" in (await gw.handle_text(999, "/start")).lower()
        assert await gw.handle_text(None, "/status") is None
        assert await orch.control_for(users[0]) and not (await orch.control_for(users[0])).is_paused(orch.clock())

    run(go())


def test_link_flow_single_use_and_rate_limit(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        repo.create_link_code(users[0], hash_token("ABCD2345"), timedelta(minutes=5))
        assert "Linked" in await gw.handle_text(111, "/link abcd2345")  # case-insensitive
        assert repo.get_user_by_telegram(111)["id"] == users[0]
        assert "invalid" in await gw.handle_text(222, "/link ABCD2345")  # used already
        for _ in range(6):
            await gw.handle_text(333, "/link WRONGCODE")
        repo.create_link_code(users[1], hash_token("GOODCODE"), timedelta(minutes=5))
        assert "Too many" in await gw.handle_text(333, "/link GOODCODE")  # brute force is throttled per chat

    run(go())


def test_commands_act_on_the_senders_own_account_only(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        repo.set_telegram(users[0], 111)
        repo.set_telegram(users[1], 222)
        await gw.handle_text(111, "/pause")
        assert (await orch.control_for(users[0])).manual_paused and not (await orch.control_for(users[1])).manual_paused
        brokers[users[1]].trades = []
        await gw.handle_text(222, "/flatten")
        assert brokers[users[0]].closed == []

    run(go())


def test_kill_is_superadmin_only(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        repo.set_telegram(users[0], 111)
        repo.set_telegram(admin, 900)
        assert "Only an administrator" in await gw.handle_text(111, "/kill")
        assert not orch.system_control.killed
        assert "KILL-SWITCH" in await gw.handle_text(900, "/kill")
        assert orch.system_control.killed

    run(go())


def test_disabled_user_loses_telegram_access(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        repo.set_telegram(users[0], 111)
        repo.set_status(users[0], "disabled")
        assert await gw.handle_text(111, "/status") is None

    run(go())


def test_alerts_route_to_the_right_chat(tmp_path):
    async def go():
        gw, orch, repo, users, admin, brokers = await setup(tmp_path)
        repo.set_telegram(users[0], 111)
        repo.set_telegram(admin, 900)
        sent = []

        async def fake_send(chat_id, text):
            sent.append(chat_id)

        gw._send = fake_send
        await gw.to_user(users[0], "x")
        await gw.to_user(users[1], "unlinked: nothing sent")
        await gw.to_admins("system")
        assert sent == [111, 900]

    run(go())
