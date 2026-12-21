"""Entrypoint for the multi-user trading service.

    python main.py                          run everything (web console + agent + Telegram)
    python main.py --generate-key           print a new APP_ENCRYPTION_KEY and exit
    python main.py --create-superadmin EMAIL  create/promote the first superadmin (prompts for a password)
    python main.py --reset-kill             clear the SYSTEM kill-switch (manual action) and exit
    python main.py --metaapi-feed           link a MetaTrader demo login that supplies prices (DATA_BROKER=metaapi)
    python main.py --ctrader-token          log in to cTrader once to create the shared market-data feed login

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
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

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


def _ctrader_service(settings):
    if not settings.ctrader_configured:
        return None
    from brokers.ctrader_service import CTraderService

    return CTraderService(settings.ctrader_client_id, settings.ctrader_client_secret.get_secret_value(), settings.ctrader_redirect_uri)


def _metaapi_service(settings):
    token = settings.metaapi_token.get_secret_value()
    if not token:
        return None
    from brokers.metaapi_service import MetaApiService

    return MetaApiService(token)


def _feed_config(settings) -> SimpleNamespace:
    return SimpleNamespace(
        data_broker=settings.data_broker, oanda_data_token=settings.oanda_data_token.get_secret_value(), oanda_data_account_id=settings.oanda_data_account_id, oanda_data_env=settings.oanda_data_env,
        ctrader_data_access_token=settings.ctrader_data_access_token.get_secret_value(), ctrader_data_refresh_token=settings.ctrader_data_refresh_token.get_secret_value(),
        metaapi_data_account_id=settings.metaapi_data_account_id, metaapi_data_env=settings.metaapi_data_env,
        ctrader_data_account_id=settings.ctrader_data_account_id, ctrader_data_env=settings.ctrader_data_env)


def _feed_token_path(settings) -> str:
    from pathlib import Path

    return str(Path(settings.database_path).with_name("ctrader_feed_tokens.enc"))


def parse_auth_code(text: str) -> str:
    """Accepts the bare code or the whole redirect URL the browser ended up on."""
    text = text.strip()
    if "code=" in text:
        q = parse_qs(urlparse(text).query)
        return (q.get("code") or [""])[0]
    return text


async def metaapi_feed_wizard(settings, ask=input, ask_secret=None, out=print) -> int:
    """One-time link of an existing MT4/MT5 login (a demo account is fine) as the shared price feed."""
    import getpass

    svc = _metaapi_service(settings)
    if svc is None:
        out("Set METAAPI_TOKEN in .env first (see README, 'MetaTrader 4/5 via MetaApi').")
        return 1
    ask_secret = ask_secret or getpass.getpass
    out("Use an existing MT4/MT5 DEMO login (for example an Exness demo). Its password is sent once to MetaApi and is not saved here.")
    platform = (ask("Platform (mt5 or mt4) [mt5]: ").strip().lower() or "mt5")
    login = ask("MT login number: ").strip()
    server = ask("Server name exactly as shown in MetaTrader (e.g. Exness-MT5Trial): ").strip()
    password = ask_secret("MT password (hidden): ")
    try:
        account_id = await svc.provision("tb-price-feed", login, password, server, platform)
    except Exception as exc:  # noqa: BLE001
        out(f"Could not link that login: {exc}")
        return 1
    out("\nLinked. Put these lines in .env:\n")
    out(f"DATA_BROKER=metaapi\nMETAAPI_DATA_ACCOUNT_ID={account_id}\nMETAAPI_DATA_ENV=practice")
    return 0


async def ctrader_token_wizard(settings, ask=input, out=print) -> int:
    """One-time login that creates the shared market-data feed (a cTrader demo account is fine)."""
    from brokers.factory import EncryptedFile

    svc = _ctrader_service(settings)
    if svc is None:
        out("Set CTRADER_CLIENT_ID and CTRADER_CLIENT_SECRET in .env first (see README, 'cTrader').")
        return 1
    out("1) Open this address, sign in with your cTrader ID and press Allow access:\n\n   " + svc.auth_url("cli") + "\n")
    out("2) Your browser then lands on a page that may show an error - that is fine. Copy the WHOLE address from the browser bar and paste it here.")
    code = parse_auth_code(ask("Address (or code): "))
    if not code:
        out("No code found.")
        return 1
    tokens = await svc.exchange(code)
    accounts = await svc.list_accounts(tokens.access_token)
    if not accounts:
        out("That login has no trading accounts. Create a demo account in cTrader first.")
        return 1
    for i, a in enumerate(accounts, 1):
        out(f"  {i}) {a['env']:<8} account {a['account_id']}  login {a['login']}  {a['broker']}")
    choice = accounts[int(ask("Which one should supply prices? (number, a demo account is fine): ").strip()) - 1]
    vault = TokenVault(settings.app_encryption_key.get_secret_value())
    EncryptedFile(_feed_token_path(settings), vault).save(tokens.to_json())
    out("\nSaved (encrypted). Put these lines in .env:\n")
    out(f"DATA_BROKER=ctrader\nCTRADER_DATA_ACCOUNT_ID={choice['account_id']}\nCTRADER_DATA_ENV={choice['env']}")
    return 0


async def run(settings) -> int:
    from agent.router import AIRouter
    from agent.tools import JsonFeedCalendar, StubCalendar
    from brokers.factory import EncryptedFile, build_market_feed, make_broker_factory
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

    claude = AIRouter(repo.get_system_settings, settings.anthropic_api_key.get_secret_value())
    log.info("AI mode: %s (Anthropic key %s)", repo.get_system_settings().ai_mode, "set" if claude.key_configured else "not set")
    live_armed = settings.live_armed
    ctrader = _ctrader_service(settings)
    market = build_market_feed(_feed_config(settings), vault, ctrader, EncryptedFile(_feed_token_path(settings), vault), live_armed, _metaapi_service(settings))
    metaapi = _metaapi_service(settings)
    broker_factory = make_broker_factory(live_armed, ctrader, metaapi)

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
                           public_base_url=settings.public_base_url, live_armed=live_armed, telegram_bot_name=settings.telegram_bot_name or None, claude_key_configured=claude.key_configured, ctrader=ctrader, metaapi=metaapi)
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
    ap.add_argument("--ctrader-token", action="store_true")
    ap.add_argument("--metaapi-feed", action="store_true")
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

    if args.metaapi_feed:
        return asyncio.run(metaapi_feed_wizard(settings))

    if args.ctrader_token:
        return asyncio.run(ctrader_token_wizard(settings))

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
