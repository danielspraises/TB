"""OANDA v20 REST adapter (async, httpx).

* Exponential backoff on HTTP 429 / 5xx and transport errors.
* Every entry carries a deterministic client id (order AND trade extensions). Before any
  retry of an ambiguous failure the adapter looks for a trade with that id, so a retry can
  never produce a second fill.
* An entry order without both a stop loss and a take profit is refused before it is sent.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime
from typing import Any, Awaitable, Callable

import pandas as pd

from brokers.base import (
    CANDLE_COLUMNS,
    AccountSummary,
    BrokerError,
    BrokerInterface,
    CloseResult,
    OpenTrade,
    OrderResult,
    Quote,
)

log = logging.getLogger(__name__)

BASE_URLS = {
    "practice": "https://api-fxpractice.oanda.com",
    "live": "https://api-fxtrade.oanda.com",
}


class _Recovered:
    """Marker: an earlier attempt of this request had in fact succeeded."""

    def __init__(self, value: Any) -> None:
        self.value = value


def _is_transport_error(exc: Exception) -> bool:
    return isinstance(exc, (asyncio.TimeoutError, ConnectionError, OSError)) or type(exc).__module__.startswith("httpx")


def _parse_time(value: str) -> datetime:
    return pd.Timestamp(value).tz_convert("UTC").floor("us").to_pydatetime()


def _price_str(price: float, instrument: str) -> str:
    return f"{price:.{3 if instrument.endswith('JPY') else 5}f}"


class OandaAdapter(BrokerInterface):
    def __init__(
        self,
        token: str,
        account_id: str,
        env: str = "practice",
        live_armed: bool = False,
        client: Any | None = None,
        max_attempts: int = 5,
        base_delay: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout: float = 15.0,
    ) -> None:
        if env not in BASE_URLS:
            raise BrokerError(f"unknown OANDA environment {env!r}")
        if env == "live" and not live_armed:
            raise BrokerError("live trading is not armed (set LIVE_TRADING_ARMED=YES_I_UNDERSTAND)")
        self.env = env
        self.account_id = account_id
        self.base_url = BASE_URLS[env]
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept-Datetime-Format": "RFC3339",
        }
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self._sleep = sleep
        if client is None:
            import httpx  # lazy: only needed for real use

            client = httpx.AsyncClient(timeout=timeout)
        self._client = client

    async def aclose(self) -> None:
        closer = getattr(self._client, "aclose", None)
        if closer:
            await closer()

    # ------------------------------------------------------------------ HTTP core
    def _backoff(self, attempt: int, retry_after: str | None = None) -> float:
        delay = min(30.0, self.base_delay * (2**attempt)) + random.uniform(0, self.base_delay / 2)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        return delay

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        recover: Callable[[], Awaitable[Any | None]] | None = None,
    ):
        """Send a request, retrying on 429/5xx/transport errors. Returns the final response
        (any non-retryable status) or `_Recovered` if `recover()` found the effect already applied."""
        last: BrokerError | None = None
        url = self.base_url + path
        for attempt in range(self.max_attempts):
            if attempt > 0 and recover is not None:
                found = await recover()
                if found is not None:
                    return _Recovered(found)
            retry_after = None
            try:
                resp = await self._client.request(method, url, params=params, json=body, headers=self._headers)
            except Exception as exc:  # noqa: BLE001
                if not _is_transport_error(exc):
                    raise
                last = BrokerError(f"transport error: {exc!r}")
            else:
                status = resp.status_code
                if status == 429 or status >= 500:
                    last = BrokerError(f"HTTP {status} on {method} {path}", status)
                    retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                else:
                    return resp
            if attempt + 1 < self.max_attempts:
                delay = self._backoff(attempt, retry_after)
                log.warning("OANDA %s %s failed (%s); retry %d in %.1fs", method, path, last, attempt + 1, delay)
                await self._sleep(delay)
        assert last is not None
        raise last

    @staticmethod
    def _json(resp) -> dict:
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            return {}

    def _check(self, resp, what: str) -> dict:
        data = self._json(resp)
        if resp.status_code >= 400:
            msg = data.get("errorMessage") or data.get("message") or "request failed"
            raise BrokerError(f"{what}: {msg}", resp.status_code, data)
        return data

    @property
    def _acct(self) -> str:
        return f"/v3/accounts/{self.account_id}"

    # ------------------------------------------------------------------ market data
    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        resp = await self._request(
            "GET", f"/v3/instruments/{instrument}/candles", params={"granularity": granularity, "count": count, "price": "M"}
        )
        data = self._check(resp, f"candles {instrument} {granularity}")
        rows = []
        for c in data.get("candles", []):
            mid = c.get("mid")
            if not mid:
                continue
            rows.append(
                (
                    pd.Timestamp(c["time"]).tz_convert("UTC"),
                    float(mid["o"]),
                    float(mid["h"]),
                    float(mid["l"]),
                    float(mid["c"]),
                    float(c.get("volume", 0)),
                    bool(c.get("complete", False)),
                )
            )
        return pd.DataFrame(rows, columns=CANDLE_COLUMNS)

    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]:
        resp = await self._request("GET", f"{self._acct}/pricing", params={"instruments": ",".join(instruments)})
        data = self._check(resp, "pricing")
        out: dict[str, Quote] = {}
        for p in data.get("prices", []):
            if not p.get("bids") or not p.get("asks"):
                continue
            out[p["instrument"]] = Quote(
                instrument=p["instrument"],
                bid=float(p["bids"][0]["price"]),
                ask=float(p["asks"][0]["price"]),
                time=_parse_time(p["time"]),
                tradeable=bool(p.get("tradeable", True)),
            )
        missing = set(instruments) - set(out)
        if missing:
            raise BrokerError(f"no pricing returned for {sorted(missing)}")
        return out

    # ------------------------------------------------------------------ account
    async def get_account_summary(self) -> AccountSummary:
        data = self._check(await self._request("GET", f"{self._acct}/summary"), "account summary")["account"]
        return AccountSummary(
            balance=float(data["balance"]),
            equity=float(data["NAV"]),
            unrealized_pnl=float(data.get("unrealizedPL", 0.0)),
            margin_used=float(data.get("marginUsed", 0.0)),
            currency=data["currency"],
            open_trade_count=int(data.get("openTradeCount", 0)),
        )

    async def get_open_trades(self) -> list[OpenTrade]:
        data = self._check(await self._request("GET", f"{self._acct}/openTrades"), "open trades")
        trades = []
        for t in data.get("trades", []):
            sl = (t.get("stopLossOrder") or {}).get("price")
            tp = (t.get("takeProfitOrder") or {}).get("price")
            trades.append(
                OpenTrade(
                    trade_id=str(t["id"]),
                    instrument=t["instrument"],
                    units=float(t["currentUnits"]),
                    entry_price=float(t["price"]),
                    stop_loss=float(sl) if sl else None,
                    take_profit=float(tp) if tp else None,
                    unrealized_pnl=float(t.get("unrealizedPL", 0.0)),
                    open_time=_parse_time(t["openTime"]) if t.get("openTime") else None,
                    client_id=(t.get("clientExtensions") or {}).get("id"),
                )
            )
        return trades

    # ------------------------------------------------------------------ orders
    async def _find_trade_by_client_id(self, client_order_id: str) -> OpenTrade | None:
        try:
            return next((t for t in await self.get_open_trades() if t.client_id == client_order_id), None)
        except BrokerError:
            return None

    async def place_market_order_with_sl_tp(
        self,
        instrument: str,
        units: float,
        stop_loss: float,
        take_profit: float,
        client_order_id: str,
    ) -> OrderResult:
        # --- hard invariants: never a naked order
        if not units or int(units) != units:
            raise BrokerError("units must be a non-zero whole number")
        if stop_loss is None or take_profit is None or stop_loss <= 0 or take_profit <= 0:
            raise BrokerError("refusing to send an entry order without both stop loss and take profit")
        if (units > 0 and not stop_loss < take_profit) or (units < 0 and not take_profit < stop_loss):
            raise BrokerError("stop loss / take profit are on the wrong sides of each other for this direction")
        if not client_order_id:
            raise BrokerError("a client order id is required")

        body = {
            "order": {
                "type": "MARKET",
                "instrument": instrument,
                "units": str(int(units)),
                "timeInForce": "FOK",
                "positionFill": "DEFAULT",
                "clientExtensions": {"id": client_order_id},
                "tradeClientExtensions": {"id": client_order_id},
                "stopLossOnFill": {"price": _price_str(stop_loss, instrument), "timeInForce": "GTC"},
                "takeProfitOnFill": {"price": _price_str(take_profit, instrument), "timeInForce": "GTC"},
            }
        }

        async def recover() -> OpenTrade | None:
            return await self._find_trade_by_client_id(client_order_id)

        resp = await self._request("POST", f"{self._acct}/orders", body=body, recover=recover)
        if isinstance(resp, _Recovered):
            return self._order_from_trade(resp.value, client_order_id)

        data = self._json(resp)
        if resp.status_code >= 400:
            text = f"{data.get('errorCode', '')} {data.get('errorMessage', '')}".upper()
            if "ALREADY_EXIST" in text or "DUPLICATE" in text:
                existing = await self._find_trade_by_client_id(client_order_id)
                if existing:
                    return self._order_from_trade(existing, client_order_id)
            raise BrokerError(f"order rejected: {data.get('errorMessage', 'unknown error')}", resp.status_code, data)

        fill = data.get("orderFillTransaction")
        opened = (fill or {}).get("tradeOpened")
        if not fill or not opened:
            reason = (data.get("orderCancelTransaction") or {}).get("reason", "no fill returned")
            raise BrokerError(f"order not filled: {reason}", resp.status_code, data)
        return OrderResult(
            trade_id=str(opened["tradeID"]),
            instrument=instrument,
            units=float(opened.get("units", units)),
            fill_price=float(opened.get("price", fill.get("price", 0.0))),
            client_order_id=client_order_id,
        )

    @staticmethod
    def _order_from_trade(trade: OpenTrade, client_order_id: str) -> OrderResult:
        return OrderResult(
            trade_id=trade.trade_id,
            instrument=trade.instrument,
            units=trade.units,
            fill_price=trade.entry_price,
            client_order_id=client_order_id,
            duplicate=True,
        )

    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None:
        if stop_loss is None or stop_loss <= 0:
            raise BrokerError("invalid stop loss")
        trades = {t.trade_id: t for t in await self.get_open_trades()}
        if trade_id not in trades:
            raise BrokerError(f"trade {trade_id} is not open")
        body = {"stopLoss": {"price": _price_str(stop_loss, trades[trade_id].instrument), "timeInForce": "GTC"}}
        self._check(await self._request("PUT", f"{self._acct}/trades/{trade_id}/orders", body=body), f"modify stop {trade_id}")

    async def close_trade(self, trade_id: str) -> CloseResult:
        resp = await self._request("PUT", f"{self._acct}/trades/{trade_id}/close", body={"units": "ALL"})
        data = self._check(resp, f"close trade {trade_id}")
        fill = data.get("orderFillTransaction") or {}
        return CloseResult(
            trade_id=trade_id,
            close_price=float(fill["price"]) if fill.get("price") else None,
            realized_pnl=float(fill["pl"]) if fill.get("pl") is not None else None,
        )

    async def close_all_trades(self) -> list[CloseResult]:
        results: list[CloseResult] = []
        failed: list[str] = []
        for t in await self.get_open_trades():
            try:
                results.append(await self.close_trade(t.trade_id))
            except BrokerError as exc:
                log.error("failed to close %s: %s", t.trade_id, exc)
                failed.append(t.trade_id)
        if failed:
            raise BrokerError(f"could not close trades: {failed}", payload=results)
        return results
