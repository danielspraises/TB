"""Builds broker adapters from stored (broker, env, account id, secret) and the shared market-data feed."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable

from brokers.base import BrokerError, BrokerInterface
from brokers.ctrader_auth import TokenSet


def make_broker_factory(live_armed: bool, ctrader: Any | None, metaapi: Any | None = None) -> Callable[..., BrokerInterface]:
    def factory(broker: str, env: str, account_id: str, secret: str, on_secret: Callable | None = None) -> BrokerInterface:
        if broker == "oanda":
            from brokers.oanda_adapter import OandaAdapter

            return OandaAdapter(secret, account_id, env=env, live_armed=live_armed)
        if broker == "ctrader":
            if ctrader is None:
                raise BrokerError("cTrader is not configured on this server (CTRADER_CLIENT_ID / CTRADER_CLIENT_SECRET)")
            return ctrader.make_adapter(env, account_id, secret, on_secret, live_armed=live_armed)
        if broker == "sim":
            from brokers.sim_broker import SimBroker

            return SimBroker(account_id)
        if broker == "metaapi":
            if metaapi is None:
                raise BrokerError("MetaApi is not configured on this server (METAAPI_TOKEN)")
            return metaapi.make_adapter(env, account_id, live_armed=live_armed)
        raise BrokerError(f"unknown broker '{broker}'")

    return factory


class EncryptedFile:
    """Tiny encrypted single-value store (used so a refreshed data-feed token survives restarts)."""

    def __init__(self, path: str, vault: Any) -> None:
        self.path, self.vault = Path(path), vault

    def load(self) -> str | None:
        try:
            return self.vault.decrypt(self.path.read_text().strip())
        except Exception:  # noqa: BLE001 - missing or unreadable: fall back to the env value
            return None

    def save(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(self.vault.encrypt(text))
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self.path)


def build_market_feed(cfg: Any, vault: Any, ctrader: Any | None, token_store: EncryptedFile, live_armed: bool, metaapi: Any | None = None) -> BrokerInterface:
    """cfg needs: data_broker, oanda_data_*, ctrader_data_*. Read-only use: candles and prices only."""
    if cfg.data_broker == "sim":
        from brokers.sim_broker import SimBroker

        return SimBroker("sim-feed")
    if cfg.data_broker == "metaapi":
        if metaapi is None:
            raise BrokerError("DATA_BROKER=metaapi needs METAAPI_TOKEN")
        if not cfg.metaapi_data_account_id:
            raise BrokerError("No MetaTrader price-feed account yet. Run:  python main.py --metaapi-feed")
        return metaapi.make_adapter(cfg.metaapi_data_env, cfg.metaapi_data_account_id, live_armed=live_armed)
    if cfg.data_broker == "ctrader":
        if ctrader is None:
            raise BrokerError("DATA_BROKER=ctrader needs CTRADER_CLIENT_ID and CTRADER_CLIENT_SECRET")
        stored = token_store.load()
        if stored:
            secret = stored
        elif cfg.ctrader_data_access_token and cfg.ctrader_data_refresh_token:
            from datetime import datetime, timedelta, timezone

            secret = TokenSet(cfg.ctrader_data_access_token, cfg.ctrader_data_refresh_token, datetime.now(timezone.utc) + timedelta(days=1)).to_json()  # refreshed on first use
        else:
            raise BrokerError("No cTrader data-feed login yet. Run:  python main.py --ctrader-token")

        async def save(text: str) -> None:
            await asyncio.to_thread(token_store.save, text)

        return ctrader.make_adapter(cfg.ctrader_data_env, cfg.ctrader_data_account_id, secret, save, live_armed=live_armed)
    if not (cfg.oanda_data_token and cfg.oanda_data_account_id):
        raise BrokerError("No market-data feed configured. Set OANDA_DATA_* or DATA_BROKER=ctrader (see README).")
    from brokers.oanda_adapter import OandaAdapter

    return OandaAdapter(cfg.oanda_data_token, cfg.oanda_data_account_id, env=cfg.oanda_data_env, live_armed=live_armed)
