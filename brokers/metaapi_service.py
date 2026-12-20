"""Creates and removes MetaApi cloud accounts for users. The MT login password is used once and never stored."""

from __future__ import annotations

from typing import Any

from brokers.base import BrokerError
from brokers.metaapi_adapter import MetaApiAdapter, SdkSession


class MetaApiService:
    def __init__(self, token: str, sdk: Any | None = None) -> None:
        self.token, self._sdk = token, sdk

    def _api(self) -> Any:
        if self._sdk is None:
            from metaapi_cloud_sdk import MetaApi  # optional dependency

            self._sdk = MetaApi(self.token)
        return self._sdk

    async def provision(self, name: str, login: str, password: str, server: str, platform: str = "mt5") -> str:
        """Returns the MetaApi account id once the account is deployed and connected to the broker."""
        if platform not in ("mt4", "mt5"):
            raise BrokerError("platform must be mt4 or mt5")
        api = self._api().metatrader_account_api
        try:
            acc = await api.create_account({"name": name[:60], "type": "cloud-g2", "login": login, "password": password, "server": server, "platform": platform, "magic": 0, "application": "MetaApi"})
        except Exception as exc:  # noqa: BLE001 - the SDK error text may echo the request; do not pass it on
            raise BrokerError(f"MetaApi could not create the account: {type(exc).__name__}") from None
        try:
            await acc.deploy()
            await acc.wait_connected()
        except Exception as exc:  # noqa: BLE001
            await self.remove(acc.id)  # wrong password/server: do not leave a billed account behind
            raise BrokerError(f"MetaApi could not log in to the MT server: {type(exc).__name__}") from None
        return str(acc.id)

    async def remove(self, account_id: str) -> None:
        try:
            acc = await self._api().metatrader_account_api.get_account(account_id)
            await acc.remove()
        except Exception:  # noqa: BLE001 - best effort; the admin can also delete it in the MetaApi dashboard
            pass

    def make_adapter(self, env: str, account_id: str, live_armed: bool = False) -> MetaApiAdapter:
        return MetaApiAdapter(self.token, account_id, env=env, live_armed=live_armed, session=SdkSession(self.token, account_id, self._sdk))
