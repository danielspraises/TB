"""App-level cTrader helper: consent URL, code exchange, account discovery, adapter factory.

One instance per server, built from the superadmin's registered Open API app (client id/secret in env).
"""

from __future__ import annotations

from typing import Any, Callable

from brokers.base import BrokerError
from brokers.ctrader_adapter import CTraderAdapter
from brokers.ctrader_auth import TokenSet, auth_url, exchange_code
from brokers.ctrader_messages import ProtoMessages
from brokers.ctrader_transport import HOSTS, PORT, CTraderConnection


class CTraderService:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, messages: Any | None = None,
                 connection_factory: Callable[[str, int, Any], Any] | None = None, http_get: Callable[[str], dict] | None = None) -> None:
        self.client_id, self.client_secret, self.redirect_uri = client_id, client_secret, redirect_uri
        self._messages, self._factory, self._http_get = messages, connection_factory, http_get

    @property
    def m(self) -> Any:
        if self._messages is None:
            self._messages = ProtoMessages()
        return self._messages

    def auth_url(self, state: str) -> str:
        return auth_url(self.client_id, self.redirect_uri, state)

    async def exchange(self, code: str) -> TokenSet:
        return await exchange_code(code, self.client_id, self.client_secret, self.redirect_uri, http_get=self._http_get)

    async def list_accounts(self, access_token: str) -> list[dict]:
        """Every trading account this login may use, demo and live, de-duplicated by account id."""
        found: dict[int, dict] = {}
        errors: list[str] = []
        for env, host in HOSTS.items():
            conn = (self._factory or (lambda h, p, m: CTraderConnection(h, p, m)))(host, PORT, self.m)
            try:
                await conn.connect()
                await conn.request(self.m.build("ApplicationAuth", clientId=self.client_id, clientSecret=self.client_secret))
                _, res = await conn.request(self.m.build("GetAccountListByAccessToken", accessToken=access_token))
                for a in getattr(res, "ctidTraderAccount", []) or []:
                    cid = int(a.ctidTraderAccountId)
                    live = bool(getattr(a, "isLive", env == "live"))
                    found[cid] = {"account_id": str(cid), "env": "live" if live else "practice", "login": str(getattr(a, "traderLogin", "") or ""), "broker": str(getattr(a, "brokerTitleShort", "") or "")}
            except (BrokerError, ConnectionError, OSError) as exc:
                errors.append(type(exc).__name__)
            finally:
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001
                    pass
        if not found and errors:
            raise BrokerError("could not reach cTrader to list your accounts")
        return sorted(found.values(), key=lambda a: (a["env"], a["account_id"]))

    def make_adapter(self, env: str, account_id: str, secret_json: str, on_secret: Callable[[str], Any] | None, live_armed: bool = False) -> CTraderAdapter:
        async def on_tokens(t: TokenSet) -> None:
            if on_secret is not None:
                await on_secret(t.to_json())

        return CTraderAdapter(self.client_id, self.client_secret, account_id, env, TokenSet.from_json(secret_json), on_tokens=on_tokens, live_armed=live_armed,
                              messages=self.m, connection_factory=self._factory, http_get=self._http_get)
