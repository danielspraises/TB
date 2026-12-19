"""cTrader Open API OAuth2: build the consent URL, exchange the code, refresh tokens.

The two endpoints below are the only places that know Spotware's URLs; if they change, change them here.
Secrets are never put in error messages or logs.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from brokers.base import BrokerError

AUTH_URL = "https://id.ctrader.com/my/settings/openapi/grantingaccess/"
TOKEN_URL = "https://openapi.ctrader.com/apps/token"
REFRESH_MARGIN = timedelta(days=1)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str
    expires_at: datetime

    def needs_refresh(self, now: datetime | None = None) -> bool:
        return (now or _utcnow()) >= self.expires_at - REFRESH_MARGIN

    def to_json(self) -> str:
        return json.dumps({"access_token": self.access_token, "refresh_token": self.refresh_token, "expires_at": self.expires_at.isoformat()})

    @classmethod
    def from_json(cls, text: str) -> "TokenSet":
        try:
            d = json.loads(text)
            return cls(str(d["access_token"]), str(d["refresh_token"]), datetime.fromisoformat(d["expires_at"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise BrokerError("stored cTrader credentials are unreadable; reconnect the account") from exc


def auth_url(client_id: str, redirect_uri: str, state: str, scope: str = "trading") -> str:
    q = urllib.parse.urlencode({"client_id": client_id, "redirect_uri": redirect_uri, "scope": scope, "product": "web", "state": state})
    return f"{AUTH_URL}?{q}"


def _default_http_get(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "fx-ai-agent"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode())
        except ValueError:
            return {"errorCode": f"HTTP_{exc.code}", "description": "token endpoint error"}
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise ConnectionError(f"cannot reach the cTrader token service: {type(exc).__name__}") from exc


async def _token_call(params: dict, http_get: Callable[[str], dict] | None, now: datetime | None) -> TokenSet:
    url = f"{TOKEN_URL}?{urllib.parse.urlencode(params)}"
    data: Any = await asyncio.to_thread(http_get or _default_http_get, url)
    if not isinstance(data, dict) or data.get("errorCode") or not data.get("accessToken"):
        code = (data or {}).get("errorCode") if isinstance(data, dict) else None
        raise BrokerError(f"cTrader token service refused the request ({code or 'bad response'})")
    expires_in = int(data.get("expiresIn") or 0) or 30 * 86400
    return TokenSet(str(data["accessToken"]), str(data.get("refreshToken") or params.get("refresh_token", "")), (now or _utcnow()) + timedelta(seconds=expires_in))


async def exchange_code(code: str, client_id: str, client_secret: str, redirect_uri: str, http_get=None, now=None) -> TokenSet:
    return await _token_call({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": client_id, "client_secret": client_secret}, http_get, now)


async def refresh_tokens(refresh_token: str, client_id: str, client_secret: str, http_get=None, now=None) -> TokenSet:
    return await _token_call({"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id, "client_secret": client_secret}, http_get, now)
