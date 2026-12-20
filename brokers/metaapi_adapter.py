"""MetaTrader 4/5 through MetaApi (cloud): one adapter for any MT broker, no desktop terminal needed.

Written against the official `metaapi-cloud-sdk` (lazy import; tests inject a fake). Field names come from the
SDK documentation and have not been run against the real service. 1 lot = 100,000 units. SL/TP are sent with the
market order and verified afterwards; a position that ends up without a stop is closed again.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pandas as pd

from brokers.base import AccountSummary, BrokerError, BrokerInterface, CloseResult, OpenTrade, OrderResult, Quote, CANDLE_COLUMNS
from brokers.ctrader_adapter import instrument_from_symbol

log = logging.getLogger("fx-agent.metaapi")

LOT = 100_000
TIMEFRAMES = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h", "D1": "1d"}
SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}


def _utc(t: Any) -> datetime:
    if isinstance(t, str):
        t = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class SdkSession:
    """Real SDK wrapper. Opens the RPC connection lazily."""

    def __init__(self, token: str, account_id: str, sdk: Any | None = None) -> None:
        self.token, self.account_id, self._sdk = token, account_id, sdk
        self.account: Any = None
        self.conn: Any = None

    async def open(self, timeout: float = 60) -> None:
        if self._sdk is None:
            from metaapi_cloud_sdk import MetaApi  # optional dependency

            self._sdk = MetaApi(self.token)
        self.account = await self._sdk.metatrader_account_api.get_account(self.account_id)
        if getattr(self.account, "state", "DEPLOYED") != "DEPLOYED":
            await self.account.deploy()
        await self.account.wait_connected()
        self.conn = self.account.get_rpc_connection()
        await self.conn.connect()
        await asyncio.wait_for(self.conn.wait_synchronized(), timeout)

    async def close(self) -> None:
        try:
            if self.conn is not None:
                await self.conn.close()
        except Exception:  # noqa: BLE001
            pass
        self.conn = self.account = None


class MetaApiAdapter(BrokerInterface):
    def __init__(self, token: str, account_id: str, env: str = "practice", live_armed: bool = False, session: SdkSession | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        if env not in ("practice", "live"):
            raise BrokerError(f"unknown environment {env!r}")
        if env == "live" and not live_armed:
            raise BrokerError("live trading is not armed (LIVE_TRADING_ARMED)")
        if not account_id:
            raise BrokerError("MetaApi account id is required")
        self.env, self._clock = env, clock
        self._s = session or SdkSession(token, account_id)
        self._lock = asyncio.Lock()
        self._symbols: dict[str, str] | None = None  # instrument -> broker symbol
        self._specs: dict[str, Any] = {}

    # ------------------------------------------------------------------ plumbing
    async def _conn(self) -> Any:
        async with self._lock:
            if self._s.conn is None:
                try:
                    await self._s.open()
                except BrokerError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    await self._s.close()
                    raise BrokerError(f"MetaApi connection failed: {type(exc).__name__}") from None
            return self._s.conn

    async def _call(self, name: str, *args: Any, retry: bool = True, **kw: Any) -> Any:
        for attempt in (0, 1):
            conn = await self._conn()
            try:
                return await getattr(conn, name)(*args, **kw)
            except (ConnectionError, asyncio.TimeoutError, OSError) as exc:
                await self._s.close()
                if attempt or not retry:
                    raise BrokerError(f"MetaApi connection lost during {name}: {type(exc).__name__}") from None
            except BrokerError:
                raise
            except Exception as exc:  # noqa: BLE001 - SDK TradeError etc.; never echo raw payloads
                code = getattr(exc, "string_code", None) or type(exc).__name__
                raise BrokerError(f"MetaApi {name} failed: {code}") from None
        raise BrokerError("unreachable")

    async def _symbol(self, instrument: str) -> str:
        if self._symbols is None:
            names = await self._call("get_symbols")
            found: dict[str, str] = {}
            for n in names or []:
                inst = instrument_from_symbol(n)
                if inst not in found or len(n) < len(found[inst]):  # plain name beats suffixed
                    found[inst] = n
            self._symbols = found
        if instrument not in self._symbols:
            raise BrokerError(f"{instrument} is not offered by this account")
        return self._symbols[instrument]

    async def _spec(self, symbol: str) -> Any:
        if symbol not in self._specs:
            self._specs[symbol] = await self._call("get_symbol_specification", symbol)
        return self._specs[symbol]

    # ------------------------------------------------------------------ data
    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        if granularity not in TIMEFRAMES:
            raise BrokerError(f"unsupported granularity {granularity!r}")
        symbol = await self._symbol(instrument)
        await self._conn()
        now = self._clock()
        sec = SECONDS[granularity]
        start = now - timedelta(seconds=sec * count * 1.7 + 3 * 86400)  # weekends have no candles
        try:
            raw = await self._s.account.get_historical_candles(symbol, TIMEFRAMES[granularity], start, count)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"MetaApi candles failed: {type(exc).__name__}") from None
        rows = []
        for c in raw or []:
            opened = _utc(c["time"])
            rows.append((pd.Timestamp(opened), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]), float(c.get("tickVolume", c.get("volume", 0)) or 0), opened.timestamp() + sec <= now.timestamp()))
        df = pd.DataFrame(rows, columns=CANDLE_COLUMNS).sort_values("time").drop_duplicates("time").reset_index(drop=True)
        return df.tail(count).reset_index(drop=True)

    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]:
        out: dict[str, Quote] = {}
        for inst in instruments:
            symbol = await self._symbol(inst)
            p = await self._call("get_symbol_price", symbol)
            if p and p.get("bid") and p.get("ask"):
                out[inst] = Quote(instrument=inst, bid=float(p["bid"]), ask=float(p["ask"]), time=_utc(p.get("time") or self._clock()), tradeable=True)
        return out

    async def get_account_summary(self) -> AccountSummary:
        a = await self._call("get_account_information")
        positions = await self._call("get_positions")
        balance, equity = float(a["balance"]), float(a["equity"])
        return AccountSummary(balance=balance, equity=equity, unrealized_pnl=equity - balance, margin_used=float(a.get("margin", 0) or 0), currency=str(a.get("currency", "USD")), open_trade_count=len(positions or []))

    def _trade(self, p: dict) -> OpenTrade:
        lots = float(p["volume"])
        units = round(lots * LOT)
        long = "BUY" in str(p["type"]).upper()
        return OpenTrade(trade_id=str(p["id"]), instrument=instrument_from_symbol(p["symbol"]), units=units if long else -units, entry_price=float(p["openPrice"]),
                         stop_loss=float(p["stopLoss"]) if p.get("stopLoss") else None, take_profit=float(p["takeProfit"]) if p.get("takeProfit") else None,
                         unrealized_pnl=float(p.get("profit", 0) or 0), open_time=_utc(p["time"]) if p.get("time") else None, client_id=p.get("clientId") or None)

    async def get_open_trades(self) -> list[OpenTrade]:
        return [self._trade(p) for p in (await self._call("get_positions")) or []]

    # ------------------------------------------------------------------ orders
    async def _find_by_client_id(self, cid: str) -> dict | None:
        for p in (await self._call("get_positions")) or []:
            if p.get("clientId") == cid:
                return p
        return None

    def _result(self, p: dict, instrument: str, cid: str, duplicate: bool = False) -> OrderResult:
        t = self._trade(p)
        return OrderResult(trade_id=t.trade_id, instrument=instrument, units=t.units, fill_price=t.entry_price, client_order_id=cid, duplicate=duplicate)

    async def place_market_order_with_sl_tp(self, instrument: str, units: float, stop_loss: float, take_profit: float, client_order_id: str) -> OrderResult:
        if not units or int(units) != units:
            raise BrokerError("units must be a non-zero whole number")
        if stop_loss is None or take_profit is None or stop_loss <= 0 or take_profit <= 0:
            raise BrokerError("refusing to send an entry order without both stop loss and take profit")
        if (units > 0 and not stop_loss < take_profit) or (units < 0 and not take_profit < stop_loss):
            raise BrokerError("stop loss / take profit are on the wrong sides of each other for this direction")
        if not client_order_id:
            raise BrokerError("a client order id is required")
        symbol = await self._symbol(instrument)
        existing = await self._find_by_client_id(client_order_id)
        if existing is not None:
            return self._result(existing, instrument, client_order_id, duplicate=True)

        quote = (await self.get_pricing([instrument])).get(instrument)
        if quote is None:
            raise BrokerError(f"no current price for {instrument}")
        long = units > 0
        ref = quote.ask if long else quote.bid
        if (long and not stop_loss < ref < take_profit) or (not long and not take_profit < ref < stop_loss):
            raise BrokerError("stop loss or take profit is on the wrong side of the current price")
        spec = await self._spec(symbol)
        step = float(spec.get("volumeStep", 0.01) or 0.01)
        lots = round(int(abs(units) / LOT / step) * step, 8)
        lots = min(lots, float(spec.get("maxVolume", lots) or lots))
        if lots < float(spec.get("minVolume", 0.01) or 0.01) or lots <= 0:
            raise BrokerError(f"{abs(units):g} units is below this symbol's minimum size")
        digits = int(spec.get("digits", 5))
        sl, tp = round(stop_loss, digits), round(take_profit, digits)
        method = "create_market_buy_order" if long else "create_market_sell_order"
        position_id = None
        try:
            res = await self._call(method, symbol, lots, sl, tp, {"clientId": client_order_id, "comment": client_order_id[:25]}, retry=False)
            position_id = str((res or {}).get("positionId") or "")
        except BrokerError:
            pos = await self._find_by_client_id(client_order_id)  # a timeout may still have filled
            if pos is None:
                raise
            position_id = str(pos["id"])
        pos = None
        for _ in range(5):
            pos = await self._find_by_client_id(client_order_id) or next((p for p in await self._call("get_positions") or [] if str(p["id"]) == position_id), None)
            if pos is not None:
                break
            await asyncio.sleep(0.2)
        if pos is None:
            raise BrokerError("order outcome unknown; it will be re-checked by its client id")
        return self._result(await self._ensure_stops(pos, sl, tp), instrument, client_order_id)

    async def _ensure_stops(self, pos: dict, sl: float, tp: float) -> dict:
        if pos.get("stopLoss"):
            return pos
        try:
            await self._call("modify_position", str(pos["id"]), sl, tp, retry=False)
            return {**pos, "stopLoss": sl, "takeProfit": tp}
        except BrokerError as exc:
            log.error("position %s has no stop loss and none could be attached (%s): closing it", pos["id"], exc)
            try:
                await self._call("close_position", str(pos["id"]), retry=False)
            finally:
                raise BrokerError("stop loss could not be attached; the position was closed for safety") from None

    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None:
        pos = next((p for p in await self._call("get_positions") or [] if str(p["id"]) == str(trade_id)), None)
        if pos is None:
            raise BrokerError(f"trade {trade_id} not found")
        spec = await self._spec(pos["symbol"])
        await self._call("modify_position", str(trade_id), round(stop_loss, int(spec.get("digits", 5))), pos.get("takeProfit") or None, retry=False)

    async def close_trade(self, trade_id: str) -> CloseResult:
        pos = next((p for p in await self._call("get_positions") or [] if str(p["id"]) == str(trade_id)), None)
        if pos is None:
            raise BrokerError(f"trade {trade_id} not found")
        await self._call("close_position", str(trade_id), retry=False)
        # MetaApi does not return the fill; report the last price and floating P/L (approximate)
        pnl = float(pos.get("profit", 0) or 0) + float(pos.get("swap", 0) or 0) + float(pos.get("commission", 0) or 0)
        return CloseResult(trade_id=str(trade_id), close_price=float(pos["currentPrice"]) if pos.get("currentPrice") else None, realized_pnl=pnl)

    async def close_all_trades(self) -> list[CloseResult]:
        results, failed = [], []
        for t in await self.get_open_trades():
            try:
                results.append(await self.close_trade(t.trade_id))
            except BrokerError as exc:
                log.error("failed to close %s: %s", t.trade_id, exc)
                failed.append(t.trade_id)
        if failed:
            raise BrokerError(f"could not close trades: {failed}", payload=results)
        return results

    async def aclose(self) -> None:
        await self._s.close()
