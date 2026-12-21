"""Free practice market: simulated live prices and simulated demo accounts. No external service, no cost.

The prices are a random walk with slow trend regimes - NOT real market data. Use it to run and test the app,
never to judge a strategy. State is in memory; a restart starts a fresh market and fresh accounts.
"""

from __future__ import annotations

import math
import random
import threading
from datetime import datetime, timezone
from typing import Callable

import pandas as pd

from brokers.base import AccountSummary, BrokerError, BrokerInterface, CANDLE_COLUMNS, CloseResult, OpenTrade, OrderResult, Quote

SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
START = {"EUR_USD": 1.0850, "GBP_USD": 1.2700, "USD_JPY": 150.00}
SPREAD_PIPS = {"EUR_USD": 0.8, "GBP_USD": 1.2, "USD_JPY": 0.9}
PIP = {"EUR_USD": 0.0001, "GBP_USD": 0.0001, "USD_JPY": 0.01}
DIGITS = {"EUR_USD": 5, "GBP_USD": 5, "USD_JPY": 3}
BACKFILL_MINUTES = 60 * 24 * 40
START_BALANCE = 10_000.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SimMarket:
    def __init__(self, clock: Callable[[], datetime] = _now, seed: int | None = None) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._rng = {i: random.Random((seed if seed is not None else random.SystemRandom().randrange(1 << 30)) + n) for n, i in enumerate(START)}
        self._bars: dict[str, list[tuple[int, float, float, float, float]]] = {i: [] for i in START}  # (minute, o, h, l, c)
        self._regime = {i: 0 for i in START}
        self._accounts: dict[str, dict] = {}
        now_min = int(clock().timestamp() // 60)
        for i in START:
            self._seed(i, now_min - BACKFILL_MINUTES, now_min)

    def _seed(self, inst: str, first: int, last: int) -> None:
        price = START[inst]
        for m in range(first, last + 1):
            price = self._step(inst, m, price)

    def _step(self, inst: str, minute: int, prev: float) -> float:
        rng = self._rng[inst]
        if rng.random() < 1 / 240:
            self._regime[inst] = rng.choice((-1, 0, 1))
        sigma = 0.00013
        ret = rng.gauss(0, sigma) + self._regime[inst] * 0.000025
        c = prev * math.exp(ret)
        wick = abs(rng.gauss(0, sigma * 0.5)) * prev
        self._bars[inst].append((minute, prev, max(prev, c) + wick, min(prev, c) - wick, c))
        return c

    def advance(self) -> None:
        with self._lock:
            now_min = int(self._clock().timestamp() // 60)
            for inst, bars in self._bars.items():
                while bars[-1][0] < now_min:
                    self._step(inst, bars[-1][0] + 1, bars[-1][4])

    # ---- market data
    def mid(self, inst: str) -> float:
        self.advance()
        return self._bars[inst][-1][4]

    def quote(self, inst: str) -> Quote:
        mid = self.mid(inst)
        half = SPREAD_PIPS[inst] * PIP[inst] / 2
        d = DIGITS[inst]
        return Quote(instrument=inst, bid=round(mid - half, d), ask=round(mid + half, d), time=self._clock(), tradeable=True)

    def candles(self, inst: str, gran: str, count: int) -> pd.DataFrame:
        if gran not in SECONDS:
            raise BrokerError(f"unsupported granularity {gran!r}")
        self.advance()
        sec = SECONDS[gran]
        now = self._clock().timestamp()
        buckets: dict[int, list[float]] = {}
        for m, o, h, l, c in self._bars[inst]:
            b = (m * 60) // sec * sec
            cur = buckets.get(b)
            if cur is None:
                buckets[b] = [o, h, l, c, 1.0]
            else:
                cur[1], cur[2], cur[3], cur[4] = max(cur[1], h), min(cur[2], l), c, cur[4] + 1
        rows = [(pd.Timestamp(datetime.fromtimestamp(b, tz=timezone.utc)), v[0], v[1], v[2], v[3], v[4], b + sec <= now) for b, v in sorted(buckets.items())]
        return pd.DataFrame(rows, columns=CANDLE_COLUMNS).tail(count).reset_index(drop=True)

    def bars_since(self, inst: str, minute: int) -> list[tuple[int, float, float, float, float]]:
        return [b for b in self._bars[inst] if b[0] >= minute]

    def account(self, account_id: str) -> dict:
        with self._lock:
            return self._accounts.setdefault(account_id, {"balance": START_BALANCE, "positions": {}, "next": 1})


_SHARED: SimMarket | None = None


def shared_market() -> SimMarket:
    global _SHARED
    if _SHARED is None:
        _SHARED = SimMarket()
    return _SHARED


def _pnl_usd(inst: str, units: float, entry: float, price: float) -> float:
    diff = units * (price - entry)
    return diff / price if inst.endswith("_JPY") else diff


class SimBroker(BrokerInterface):
    """A simulated demo account on the shared simulated market."""

    def __init__(self, account_id: str = "sim-1", market: SimMarket | None = None) -> None:
        self.market, self.account_id = market or shared_market(), account_id

    def _acct(self) -> dict:
        a = self.market.account(self.account_id)
        self._settle(a)
        return a

    def _settle(self, a: dict) -> None:
        """Close positions whose stop or target was touched by a price bar since the last check (stop wins a tie)."""
        self.market.advance()
        for tid, p in list(a["positions"].items()):
            long = p["units"] > 0
            for m, o, h, l, c in self.market.bars_since(p["inst"], p["checked"]):
                hit_sl = l <= p["sl"] if long else h >= p["sl"]
                hit_tp = h >= p["tp"] if long else l <= p["tp"]
                if hit_sl or hit_tp:
                    px = p["sl"] if hit_sl else p["tp"]
                    a["balance"] += _pnl_usd(p["inst"], p["units"], p["entry"], px)
                    del a["positions"][tid]
                    break
            else:
                p["checked"] = int(self.market._clock().timestamp() // 60)

    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        if instrument not in START:
            raise BrokerError(f"{instrument} is not offered by the simulator")
        return self.market.candles(instrument, granularity, count)

    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]:
        return {i: self.market.quote(i) for i in instruments if i in START}

    def _trade(self, tid: str, p: dict) -> OpenTrade:
        px = self.market.mid(p["inst"])
        return OpenTrade(trade_id=tid, instrument=p["inst"], units=p["units"], entry_price=p["entry"], stop_loss=p["sl"], take_profit=p["tp"],
                         unrealized_pnl=_pnl_usd(p["inst"], p["units"], p["entry"], px), open_time=p["opened"], client_id=p["cid"])

    async def get_account_summary(self) -> AccountSummary:
        a = self._acct()
        pnl = sum(t.unrealized_pnl for t in (self._trade(k, p) for k, p in a["positions"].items()))
        margin = sum(abs(p["units"]) / 30 for p in a["positions"].values())
        return AccountSummary(balance=a["balance"], equity=a["balance"] + pnl, unrealized_pnl=pnl, margin_used=margin, currency="USD", open_trade_count=len(a["positions"]))

    async def get_open_trades(self) -> list[OpenTrade]:
        a = self._acct()
        return [self._trade(k, p) for k, p in a["positions"].items()]

    async def place_market_order_with_sl_tp(self, instrument: str, units: float, stop_loss: float, take_profit: float, client_order_id: str) -> OrderResult:
        if not units or int(units) != units:
            raise BrokerError("units must be a non-zero whole number")
        if stop_loss is None or take_profit is None or stop_loss <= 0 or take_profit <= 0:
            raise BrokerError("refusing to send an entry order without both stop loss and take profit")
        if (units > 0 and not stop_loss < take_profit) or (units < 0 and not take_profit < stop_loss):
            raise BrokerError("stop loss / take profit are on the wrong sides of each other for this direction")
        if not client_order_id:
            raise BrokerError("a client order id is required")
        if instrument not in START:
            raise BrokerError(f"{instrument} is not offered by the simulator")
        a = self._acct()
        for tid, p in a["positions"].items():
            if p["cid"] == client_order_id:
                return OrderResult(trade_id=tid, instrument=instrument, units=p["units"], fill_price=p["entry"], client_order_id=client_order_id, duplicate=True)
        q = self.market.quote(instrument)
        px = q.ask if units > 0 else q.bid
        if (units > 0 and not stop_loss < px < take_profit) or (units < 0 and not take_profit < px < stop_loss):
            raise BrokerError("stop loss or take profit is on the wrong side of the current price")
        tid = f"S{a['next']}"
        a["next"] += 1
        a["positions"][tid] = {"inst": instrument, "units": units, "entry": px, "sl": stop_loss, "tp": take_profit, "cid": client_order_id, "opened": q.time, "checked": int(q.time.timestamp() // 60)}
        return OrderResult(trade_id=tid, instrument=instrument, units=units, fill_price=px, client_order_id=client_order_id)

    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None:
        a = self._acct()
        if trade_id not in a["positions"]:
            raise BrokerError(f"trade {trade_id} not found")
        a["positions"][trade_id]["sl"] = stop_loss

    async def close_trade(self, trade_id: str) -> CloseResult:
        a = self._acct()
        p = a["positions"].get(trade_id)
        if p is None:
            raise BrokerError(f"trade {trade_id} not found")
        q = self.market.quote(p["inst"])
        px = q.bid if p["units"] > 0 else q.ask
        pnl = _pnl_usd(p["inst"], p["units"], p["entry"], px)
        a["balance"] += pnl
        del a["positions"][trade_id]
        return CloseResult(trade_id=trade_id, close_price=px, realized_pnl=pnl)

    async def close_all_trades(self) -> list[CloseResult]:
        return [await self.close_trade(t.trade_id) for t in await self.get_open_trades()]
