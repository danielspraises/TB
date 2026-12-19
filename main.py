"""Entrypoint for the multi-user trading service.

    python main.py                          run everything (web console + agent + Telegram)
    python main.py --generate-key           print a new APP_ENCRYPTION_KEY and exit
    python main.py --create-superadmin EMAIL  create/promote the first superadmin (prompts for a password)
    python main.py --reset-kill             clear the SYSTEM kill-switch (manual action) and exit

Analysis runs once per pair for all users; every user's order passes through that user's own hard
risk gate (see core/orchestrator.py).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import signal
import sys
import threading
from datetime import datetime, timezone

from accounts.repo import AccountsRepo
from accounts.security import TokenVault, hash_password, validate_email, validate_password
from storage.db import ControlState, Database

log = logging.getLogger("fx-agent")


def create_superadmin(repo: AccountsRepo, email: str, password: str) -> str:
    """Create a superadmin, or promote/reset an existing user. Returns what happened."""
    email = validate_email(email)
    validate_password(password)
    existing = repo.get_user_by_email(email)
    if existing:
        repo.set_password(existing["id"], hash_password(password))
        repo.set_role(existing["id"], "superadmin")
        repo.set_status(existing["id"], "active")
        return "updated"
    repo.create_user(email, email.split("@")[0], "superadmin", None, None, password_hash=hash_password(password), status="active")
    return "created"


async def run(settings) -> int:
    from agent.claude_client import ClaudeClient
    from agent.tools import JsonFeedCalendar, StubCalendar
    from brokers.oanda_adapter import OandaAdapter
    from comms.telegram_bot import TelegramGateway
    from config import load_pairs
    from core.orchestrator import Orchestrator
    from web.app import create_app
    from web.bridge import Bridge

    loop = asyncio.get_running_loop()
    db = Database(settings.database_path)
    await db.connect()
    repo = AccountsRepo(settings.database_path)
    vault = TokenVault(settings.app_encryption_key.get_secret_value())
    if repo.count_superadmins() == 0:
        log.warning("No superadmin exists yet. Run:  python main.py --create-superadmin you@example.com")

    sys_settings = repo.get_system_settings()
    claude = ClaudeClient(
        api_key=settings.anthropic_api_key.get_secret_value(),
        model_analysis=sys_settings.claude_model_analysis,
        model_light=sys_settings.claude_model_light,
        total_timeout_s=sys_settings.claude_total_timeout_s,
    )
    live_armed = settings.live_armed
    market = OandaAdapter(settings.oanda_data_token.get_secret_value(), settings.oanda_data_account_id, env=settings.oanda_data_env, live_armed=live_armed)

    def broker_factory(env: str, account_id: str, token: str):
        return OandaAdapter(token, account_id, env=env, live_armed=live_armed)

    calendar = JsonFeedCalendar(settings.econ_calendar_url) if settings.econ_calendar_url else StubCalendar()
    orch = Orchestrator(db=db, repo=repo, vault=vault, claude=claude, market_broker=market, all_pairs=load_pairs(settings.pairs_file),
                        broker_factory=broker_factory, calendar=calendar, live_armed=live_armed)
    await orch.start()

    gateway = None
    if settings.telegram_bot_token.get_secret_value():
        gateway = TelegramGateway(settings.telegram_bot_token.get_secret_value(), orch, repo, db)
        orch.notifier = gateway
        await gateway.start()
    else:
        log.warning("TELEGRAM_BOT_TOKEN not set: no Telegram alerts or commands")

    flask_app = create_app(repo, vault, Bridge(loop), orch, settings.database_path, cookie_secure=settings.cookie_secure,
                           public_base_url=settings.public_base_url, live_armed=live_armed, telegram_bot_name=settings.telegram_bot_name or None)
    from werkzeug.serving import make_server

    server = make_server(settings.web_host, settings.web_port, flask_app, threaded=True)
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    log.info("Web console on http://%s:%s (public URL %s)", settings.web_host, settings.web_port, settings.public_base_url)
    if settings.web_host not in ("127.0.0.1", "localhost", "::1") and not settings.cookie_secure:
        log.warning("The console is reachable from the network without COOKIE_SECURE: put it behind HTTPS.")

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(orch.run_cycle, "cron", minute="0,15,30,45", second=5, id="cycle", max_instances=1, coalesce=True, misfire_grace_time=60)
    scheduler.add_job(orch.check_locks_all, "interval", seconds=60, id="locks", max_instances=1, coalesce=True)
    scheduler.add_job(orch.reconcile_all, "interval", seconds=settings.reconcile_interval_seconds, id="reconcile", max_instances=1, coalesce=True)
    scheduler.add_job(orch.daily_summary, "cron", hour=21, minute=0, id="daily", max_instances=1)
    scheduler.start()
    await orch.notifier.to_admins("Trading service started.")

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    await stop.wait()

    log.info("Shutting down (open trades keep their broker-side SL/TP)...")
    scheduler.shutdown(wait=False)
    server.shutdown()
    if gateway:
        await gateway.stop()
    await orch.shutdown()
    await market.aclose()
    await db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Multi-user AI Forex trading service")
    ap.add_argument("--generate-key", action="store_true")
    ap.add_argument("--create-superadmin", metavar="EMAIL")
    ap.add_argument("--reset-kill", action="store_true")
    args = ap.parse_args(argv)

    if args.generate_key:
        print(TokenVault.generate_key())
        return 0

    from config.settings import get_settings

    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.create_superadmin:
        repo = AccountsRepo(settings.database_path)
        pw = getpass.getpass("Password (12+ characters): ")
        if pw != getpass.getpass("Repeat password: "):
            print("Passwords don't match.", file=sys.stderr)
            return 1
        try:
            print(f"Superadmin {create_superadmin(repo, args.create_superadmin, pw)}. Sign in at {settings.public_base_url}")
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        return 0

    if args.reset_kill:
        async def _reset() -> None:
            db = Database(settings.database_path)
            await db.connect()
            await ControlState(db).reset_kill()
            await db.close()
        asyncio.run(_reset())
        print("System kill-switch cleared. Users must resume their own accounts.")
        return 0

    try:
        return asyncio.run(run(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
