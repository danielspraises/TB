"""BrokerInterface for cTrader (Spotware Open API).

Notes on the protocol that shape this file
- Prices on the wire (spots, trendbars, relative distances) are integers scaled by 1e5, whatever the symbol's digits.
- Volumes are in "cents of a unit": 1 unit = 100 volume.
- A market order cannot carry absolute SL/TP, so entries are sent with RELATIVE stop/target (the position is never
  naked), then both levels are amended to their exact absolute prices. If a stop cannot be attached the position is
  closed again immediately.
- Orders are idempotent through the position `label` (our deterministic client order id).
- The connection is lazy and self-healing: any call reconnects, re-authenticates (refreshing the OAuth token if needed)
  and re-subscribes to prices.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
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
from brokers.ctrader_auth import TokenSet, refresh_tokens
from brokers.ctrader_transport import HOSTS, PORT, CTraderConnection

log = logging.getLogger("fx-agent.ctrader")

PRICE_SCALE = 100_000
PERIOD_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
# the API limits how far back one trendbar request may reach
MAX_RANGE_SECONDS = {"M1": 3.5 * 86400, "M5": 3.5 * 86400, "M15": 35 * 86400, "M30": 35 * 86400, "H1": 35 * 86400, "H4": 366 * 86400, "D1": 1830 * 86400}
TOKEN_ERRORS = ("TOKEN", "INVALID_ACCESS", "ACCESS_DENIED")

OnTokens = Callable[[TokenSet], Awaitable[None]]


def instrument_from_symbol(name: str) -> str:
    m = re.match(r"^([A-Z]{6})(?:[^A-Z].*|[a-z]+)?$", name)  # EURUSD, EURUSD.r, EURUSDm
    return f"{m.group(1)[:3]}_{m.group(1)[3:]}" if m else name


@dataclass
class SymInfo:
    symbol_id: int
    name: str
    digits: int
    min_volume: int
    max_volume: int
    step_volume: int


class CTraderAdapter(BrokerInterface):
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        account_id: str | int,
        env: str,
        tokens: TokenSet,
        on_tokens: OnTokens | None = None,
        live_armed: bool = False,
        messages: Any | None = None,
        connection_factory: Callable[[str, int, Any], CTraderConnection] | None = None,
        http_get: Callable[[str], dict] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        spot_wait_s: float = 4.0,
        fill_wait_s: float = 20.0,
    ) -> None:
        if env not in HOSTS:
            raise BrokerError(f"unknown cTrader environment {env!r}")
        if env == "live" and not live_armed:
            raise BrokerError("live trading is not armed (set LIVE_TRADING_ARMED=YES_I_UNDERSTAND)")
        try:
            self.ctid = int(account_id)
        except (TypeError, ValueError) as exc:
            raise BrokerError("cTrader account id must be a number") from exc
        self.client_id, self.client_secret, self.env, self.tokens, self.on_tokens = client_id, client_secret, env, tokens, on_tokens
        if messages is None:
            from brokers.ctrader_messages import ProtoMessages

            messages = ProtoMessages()
        self.m = messages
        self._factory = connection_factory or (lambda host, port, m: CTraderConnection(host, port, m))
        self._http_get, self._clock = http_get, clock
        self.spot_wait_s, self.fill_wait_s = spot_wait_s, fill_wait_s

        self._conn: CTraderConnection | None = None
        self._ready = False
        self._lock = asyncio.Lock()
        self._names: dict[int, str] = {}  # symbolId -> broker symbol name
        self._by_instrument: dict[str, int] = {}
        self._info: dict[int, SymInfo] = {}
        self._subscribed: set[int] = set()
        self._spots: dict[int, tuple[float, float, datetime]] = {}
        self._spot_events: dict[int, asyncio.Event] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._asset_names: dict[int, str] = {}
        self._currency: str | None = None
        self._warned_pnl = False

    # ------------------------------------------------------------------ connection
    def _on_event(self, name: str, msg: Any) -> None:
        if name == "SpotEvent":
            sid = int(msg.symbolId)
            old = self._spots.get(sid, (0.0, 0.0, self._clock()))
            bid = getattr(msg, "bid", 0) or 0
            ask = getattr(msg, "ask", 0) or 0
            ts = getattr(msg, "timestamp", 0) or 0
            when = datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else self._clock()
            self._spots[sid] = (bid / PRICE_SCALE if bid else old[0], ask / PRICE_SCALE if ask else old[1], when)
            ev = self._spot_events.get(sid)
            if ev:
                ev.set()
        elif name == "ExecutionEvent":
            self._resolve_waiters(msg)
        elif name == "AccountsTokenInvalidatedEvent":
            log.warning("cTrader invalidated the access token for account %s", self.ctid)
            self._ready = False

    def _resolve_waiters(self, ev: Any) -> None:
        etype = self.m.enum_name("ExecutionType", getattr(ev, "executionType", 0))
        position = getattr(ev, "position", None)
        order = getattr(ev, "order", None)
        labels = {getattr(getattr(x, "tradeData", None), "label", "") for x in (position, order) if x is not None} - {""}
        keys = set(labels)
        if position is not None and getattr(position, "positionId", 0):
            keys.add(f"pos:{int(position.positionId)}")
        for key in keys:
            fut = self._waiters.get(key)
            if fut is None or fut.done():
                continue
            if etype in ("ORDER_FILLED", "ORDER_PARTIAL_FILL"):
                fut.set_result(ev)
            elif etype in ("ORDER_REJECTED", "ORDER_CANCELLED", "ORDER_EXPIRED"):
                fut.set_exception(BrokerError(f"order {etype.lower().replace('_', ' ')}: {getattr(ev, 'errorCode', '') or 'no reason given'}", payload=ev))

    async def _ensure_ready(self) -> CTraderConnection:
        async with self._lock:
            if self._ready and self._conn is not None and not self._conn.closed:
                return self._conn
            await self._reset()
            conn = self._factory(HOSTS[self.env], PORT, self.m)
            conn.add_listener(self._on_event)
            await conn.connect()
            self._conn = conn
            try:
                await conn.request(self.m.build("ApplicationAuth", clientId=self.client_id, clientSecret=self.client_secret))
                await self._refresh_if_due()
                try:
                    await conn.request(self.m.build("AccountAuth", ctidTraderAccountId=self.ctid, accessToken=self.tokens.access_token))
                except BrokerError as exc:
                    if not any(t in str(exc).upper() for t in TOKEN_ERRORS):
                        raise
                    await self._refresh(force=True)  # the token was revoked or expired early: refresh once and retry
                    await conn.request(self.m.build("AccountAuth", ctidTraderAccountId=self.ctid, accessToken=self.tokens.access_token))
                if not self._names:
                    _, res = await conn.request(self.m.build("SymbolsList", ctidTraderAccountId=self.ctid, includeArchivedSymbols=False))
                    self._names = {int(s.symbolId): s.symbolName for s in res.symbol}
                    self._by_instrument = {}
                    for sid, name in sorted(self._names.items(), key=lambda kv: len(kv[1])):  # shortest raw name wins ("EURUSD" over "EURUSD.r")
                        self._by_instrument.setdefault(instrument_from_symbol(name), sid)
                self._ready = True
                if self._subscribed:
                    await self._subscribe(sorted(self._subscribed))
            except BaseException:
                await self._reset()
                raise
            return conn

    async def _reset(self) -> None:
        self._ready = False
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._spots.clear()
        self._spot_events.clear()

    async def _refresh_if_due(self) -> None:
        if self.tokens.needs_refresh(self._clock()):
            await self._refresh()

    async def _refresh(self, force: bool = False) -> None:
        new = await refresh_tokens(self.tokens.refresh_token, self.client_id, self.client_secret, http_get=self._http_get, now=self._clock())
        self.tokens = new
        if self.on_tokens is not None:
            await self.on_tokens(new)

    async def _call(self, name: str, retry: bool = True, **fields: Any) -> Any:
        """Send a request; on a dropped connection reconnect and (for idempotent reads) try once more."""
        for attempt in (1, 2):
            conn = await self._ensure_ready()
            try:
                _, res = await conn.request(self.m.build(name, **fields))
                return res
            except (ConnectionError, asyncio.TimeoutError) as exc:
                self._ready = False
                if not retry or attempt == 2:
                    raise
                log.warning("cTrader %s failed (%s); reconnecting", name, type(exc).__name__)

    async def aclose(self) -> None:
        async with self._lock:
            await self._reset()

    # ------------------------------------------------------------------ symbols
    async def _symbol(self, instrument: str) -> SymInfo:
        await self._ensure_ready()
        sid = self._by_instrument.get(instrument)
        if sid is None:
            raise BrokerError(f"{instrument} is not offered by this cTrader account")
        info = self._info.get(sid)
        if info is None:
            res = await self._call("SymbolById", ctidTraderAccountId=self.ctid, symbolId=[sid])
            s = res.symbol[0]
            info = SymInfo(sid, self._names.get(sid, instrument), int(s.digits), int(getattr(s, "minVolume", 0) or 1), int(getattr(s, "maxVolume", 0) or 10**12), int(getattr(s, "stepVolume", 0) or 1))
            self._info[sid] = info
        return info

    def _instrument_of(self, symbol_id: int) -> str:
        return instrument_from_symbol(self._names.get(symbol_id, str(symbol_id)))

    # ------------------------------------------------------------------ market data
    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        if granularity not in PERIOD_SECONDS:
            raise BrokerError(f"unsupported granularity {granularity!r}")
        info = await self._symbol(instrument)
        sec = PERIOD_SECONDS[granularity]
        now = self._clock()
        span = min(MAX_RANGE_SECONDS[granularity], count * sec * 1.7 + 3 * 86400)
        res = await self._call(
            "GetTrendbars",
            ctidTraderAccountId=self.ctid,
            fromTimestamp=int((now.timestamp() - span) * 1000),
            toTimestamp=int(now.timestamp() * 1000),
            period=self.m.enum("TrendbarPeriod", granularity),
            symbolId=info.symbol_id,
        )
        rows = []
        for tb in res.trendbar:
            low = int(tb.low)
            opened = datetime.fromtimestamp(int(tb.utcTimestampInMinutes) * 60, tz=timezone.utc)
            rows.append((
                pd.Timestamp(opened),
                (low + int(getattr(tb, "deltaOpen", 0) or 0)) / PRICE_SCALE,
                (low + int(getattr(tb, "deltaHigh", 0) or 0)) / PRICE_SCALE,
                low / PRICE_SCALE,
                (low + int(getattr(tb, "deltaClose", 0) or 0)) / PRICE_SCALE,
                float(getattr(tb, "volume", 0) or 0),
                opened.timestamp() + sec <= now.timestamp(),
            ))
        rows.sort(key=lambda r: r[0])
        return pd.DataFrame(rows[-count:], columns=CANDLE_COLUMNS)

    async def _subscribe(self, ids: list[int]) -> None:
        conn = await self._ensure_ready_nolock()
        await conn.request(self.m.build("SubscribeSpots", ctidTraderAccountId=self.ctid, symbolId=ids, subscribeToSpotTimestamp=True))

    async def _ensure_ready_nolock(self) -> CTraderConnection:
        if self._conn is None or self._conn.closed:
            raise ConnectionError("cTrader connection is not open")
        return self._conn

    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]:
        infos = [await self._symbol(i) for i in instruments]
        new = [x.symbol_id for x in infos if x.symbol_id not in self._subscribed]
        if new:
            for sid in new:
                self._spot_events.setdefault(sid, asyncio.Event())
            await self._call("SubscribeSpots", ctidTraderAccountId=self.ctid, symbolId=new, subscribeToSpotTimestamp=True)
            self._subscribed.update(new)
        out: dict[str, Quote] = {}
        for inst, x in zip(instruments, infos):
            if x.symbol_id not in self._spots:
                ev = self._spot_events.setdefault(x.symbol_id, asyncio.Event())
                try:
                    await asyncio.wait_for(ev.wait(), self.spot_wait_s)
                except asyncio.TimeoutError:
                    continue
            bid, ask, when = self._spots.get(x.symbol_id, (0.0, 0.0, self._clock()))
            if bid > 0 and ask > 0:
                out[inst] = Quote(instrument=inst, bid=bid, ask=ask, time=when, tradeable=True)
        return out

    # ------------------------------------------------------------------ account
    async def _currency_name(self, deposit_asset_id: int) -> str:
        if not self._asset_names:
            res = await self._call("AssetList", ctidTraderAccountId=self.ctid)
            self._asset_names = {int(a.assetId): a.name for a in res.asset}
        return self._asset_names.get(int(deposit_asset_id), "USD")

    async def _positions(self) -> list[Any]:
        res = await self._call("Reconcile", ctidTraderAccountId=self.ctid)
        return list(res.position)

    async def _unrealized(self, positions: list[Any], currency: str, money_digits: int) -> dict[int, float]:
        """Per-position net unrealised P/L in account currency (best effort; falls back for same-currency quotes)."""
        if not positions:
            return {}
        try:
            res = await self._call("GetPositionUnrealizedPnL", ctidTraderAccountId=self.ctid)
            md = int(getattr(res, "moneyDigits", money_digits) or money_digits)
            return {int(p.positionId): float(getattr(p, "netUnrealizedPnL", 0)) / 10**md for p in res.positionUnrealizedPnL}
        except BrokerError:
            if not self._warned_pnl:
                log.warning("broker does not report unrealised P/L; approximating it for pairs quoted in %s only", currency)
                self._warned_pnl = True
        out: dict[int, float] = {}
        for p in positions:
            inst = self._instrument_of(int(p.tradeData.symbolId))
            if not inst.endswith("_" + currency):
                out[int(p.positionId)] = 0.0
                continue
            quote = (await self.get_pricing([inst])).get(inst)
            if quote is None:
                out[int(p.positionId)] = 0.0
                continue
            units = int(p.tradeData.volume) / 100
            buy = self.m.enum_name("TradeSide", p.tradeData.tradeSide) == "BUY"
            out[int(p.positionId)] = ((quote.bid - p.price) if buy else (p.price - quote.ask)) * units
        return out

    async def get_account_summary(self) -> AccountSummary:
        res = await self._call("Trader", ctidTraderAccountId=self.ctid)
        t = res.trader
        md = int(getattr(t, "moneyDigits", 2) or 2)
        balance = float(t.balance) / 10**md
        currency = await self._currency_name(getattr(t, "depositAssetId", 0))
        self._currency = currency
        positions = await self._positions()
        pnl = sum((await self._unrealized(positions, currency, md)).values())
        margin = sum(float(getattr(p, "usedMargin", 0) or 0) / 10 ** int(getattr(p, "moneyDigits", md) or md) for p in positions)
        return AccountSummary(balance=balance, equity=balance + pnl, unrealized_pnl=pnl, margin_used=margin, currency=currency, open_trade_count=len(positions))

    def _to_trade(self, p: Any, pnl: float = 0.0) -> OpenTrade:
        td = p.tradeData
        buy = self.m.enum_name("TradeSide", td.tradeSide) == "BUY"
        units = int(td.volume) / 100
        ts = getattr(td, "openTimestamp", 0) or 0
        return OpenTrade(
            trade_id=str(int(p.positionId)),
            instrument=self._instrument_of(int(td.symbolId)),
            units=units if buy else -units,
            entry_price=float(p.price),
            stop_loss=float(p.stopLoss) if getattr(p, "stopLoss", 0) else None,
            take_profit=float(p.takeProfit) if getattr(p, "takeProfit", 0) else None,
            unrealized_pnl=pnl,
            open_time=datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else None,
            client_id=getattr(td, "label", "") or None,
        )

    async def get_open_trades(self) -> list[OpenTrade]:
        positions = await self._positions()
        pnl = await self._unrealized(positions, self._currency or "USD", 2)
        return [self._to_trade(p, pnl.get(int(p.positionId), 0.0)) for p in positions]

    async def _find_by_label(self, label: str) -> Any | None:
        for p in await self._positions():
            if getattr(p.tradeData, "label", "") == label:
                return p
        return None

    # ------------------------------------------------------------------ orders
    @staticmethod
    def _round_price(price: float, digits: int) -> float:
        return round(price, digits)

    async def place_market_order_with_sl_tp(self, instrument: str, units: float, stop_loss: float, take_profit: float, client_order_id: str) -> OrderResult:
        # --- hard invariants: never a naked order
        if not units or int(units) != units:
            raise BrokerError("units must be a non-zero whole number")
        if stop_loss is None or take_profit is None or stop_loss <= 0 or take_profit <= 0:
            raise BrokerError("refusing to send an entry order without both stop loss and take profit")
        if (units > 0 and not stop_loss < take_profit) or (units < 0 and not take_profit < stop_loss):
            raise BrokerError("stop loss / take profit are on the wrong sides of each other for this direction")
        if not client_order_id:
            raise BrokerError("a client order id is required")

        info = await self._symbol(instrument)
        existing = await self._find_by_label(client_order_id)
        if existing is not None:
            return self._result_from_position(existing, instrument, client_order_id, duplicate=True)

        quote = (await self.get_pricing([instrument])).get(instrument)
        if quote is None:
            raise BrokerError(f"no current price for {instrument}")
        long = units > 0
        ref = quote.ask if long else quote.bid
        step = 10 ** (5 - info.digits) if info.digits < 5 else 1
        rel_sl = round(((ref - stop_loss) if long else (stop_loss - ref)) * PRICE_SCALE / step) * step
        rel_tp = round(((take_profit - ref) if long else (ref - take_profit)) * PRICE_SCALE / step) * step
        if rel_sl <= 0 or rel_tp <= 0:
            raise BrokerError("stop loss or take profit is on the wrong side of the current price")
        volume = int(abs(units) * 100)
        volume -= volume % max(info.step_volume, 1)
        volume = min(volume, info.max_volume)
        if volume < info.min_volume:
            raise BrokerError(f"{abs(units):g} units is below this symbol's minimum size")

        loop = asyncio.get_running_loop()
        waiter: asyncio.Future = loop.create_future()
        self._waiters[client_order_id] = waiter
        try:
            try:
                await self._call(
                    "NewOrder", retry=False,
                    ctidTraderAccountId=self.ctid, symbolId=info.symbol_id,
                    orderType=self.m.enum("OrderType", "MARKET"), tradeSide=self.m.enum("TradeSide", "BUY" if long else "SELL"),
                    volume=volume, relativeStopLoss=int(rel_sl), relativeTakeProfit=int(rel_tp),
                    label=client_order_id, clientOrderId=client_order_id[:50],
                )
                fill = await asyncio.wait_for(waiter, self.fill_wait_s)
                position = fill.position
            except (ConnectionError, asyncio.TimeoutError):
                # outcome unknown: look for the position before saying anything
                self._ready = False
                position = await self._find_by_label(client_order_id)
                if position is None:
                    raise BrokerError("order outcome unknown (connection lost); it will be re-checked by its client id") from None
        finally:
            self._waiters.pop(client_order_id, None)

        position = await self._secure_levels(position, info, stop_loss, take_profit, long)
        return self._result_from_position(position, instrument, client_order_id)

    async def _secure_levels(self, position: Any, info: SymInfo, stop_loss: float, take_profit: float, long: bool) -> Any:
        """Amend to the exact absolute SL/TP; if no stop can be guaranteed, close the position again."""
        pid = int(position.positionId)
        try:
            await self._call("AmendPositionSLTP", retry=False, ctidTraderAccountId=self.ctid, positionId=pid,
                             stopLoss=self._round_price(stop_loss, info.digits), takeProfit=self._round_price(take_profit, info.digits))
            return await self._find_position(pid) or position
        except (BrokerError, ConnectionError, asyncio.TimeoutError) as exc:
            current = await self._find_position(pid)
            if current is not None and getattr(current, "stopLoss", 0):
                log.warning("could not set exact SL/TP on %s (%s); the relative stop is in place", pid, exc)
                return current
            log.error("position %s has no stop loss and none could be attached (%s): closing it", pid, exc)
            try:
                await self.close_trade(str(pid))
            finally:
                raise BrokerError(f"stop loss could not be attached; the position was closed for safety ({exc})") from None

    async def _find_position(self, position_id: int) -> Any | None:
        for p in await self._positions():
            if int(p.positionId) == position_id:
                return p
        return None

    def _result_from_position(self, p: Any, instrument: str, client_order_id: str, duplicate: bool = False) -> OrderResult:
        t = self._to_trade(p)
        return OrderResult(trade_id=t.trade_id, instrument=instrument, units=t.units, fill_price=t.entry_price, client_order_id=client_order_id, duplicate=duplicate)

    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None:
        p = await self._find_position(int(trade_id))
        if p is None:
            raise BrokerError(f"trade {trade_id} not found")
        info = await self._symbol(self._instrument_of(int(p.tradeData.symbolId)))
        fields: dict[str, Any] = {"ctidTraderAccountId": self.ctid, "positionId": int(trade_id), "stopLoss": self._round_price(stop_loss, info.digits)}
        if getattr(p, "takeProfit", 0):
            fields["takeProfit"] = float(p.takeProfit)  # an amend without a target would remove it
        await self._call("AmendPositionSLTP", retry=False, **fields)

    async def close_trade(self, trade_id: str) -> CloseResult:
        p = await self._find_position(int(trade_id))
        if p is None:
            raise BrokerError(f"trade {trade_id} not found")
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        key = f"pos:{int(trade_id)}"
        self._waiters[key] = waiter
        try:
            await self._call("ClosePosition", retry=False, ctidTraderAccountId=self.ctid, positionId=int(trade_id), volume=int(p.tradeData.volume))
            try:
                ev = await asyncio.wait_for(waiter, self.fill_wait_s)
            except asyncio.TimeoutError:
                raise BrokerError(f"close of trade {trade_id} not confirmed in time") from None
        finally:
            self._waiters.pop(key, None)
        deal = getattr(ev, "deal", None)
        detail = getattr(deal, "closePositionDetail", None) if deal is not None and self.m.has(deal, "closePositionDetail") else None
        pnl = None
        if detail is not None:
            md = int(getattr(detail, "moneyDigits", 2) or 2)
            pnl = (float(getattr(detail, "grossProfit", 0)) + float(getattr(detail, "swap", 0)) + float(getattr(detail, "commission", 0))) / 10**md
        price = float(deal.executionPrice) if deal is not None and getattr(deal, "executionPrice", 0) else None
        return CloseResult(trade_id=trade_id, close_price=price, realized_pnl=pnl)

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
