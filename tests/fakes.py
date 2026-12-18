"""Test doubles shared by several test modules."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from brokers.base import (
    AccountSummary,
    BrokerError,
    BrokerInterface,
    CloseResult,
    OpenTrade,
    OrderResult,
    Quote,
)


def synthetic_candles(n: int = 400, seed: int = 7, drift: float = 0.0, vol: float = 0.0004, start: float = 1.1, freq: str = "h", end: datetime | None = None, last_incomplete: bool = True) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start + np.cumsum(rng.normal(drift, vol, n))
    open_ = np.concatenate([[start], close[:-1]])
    wick = np.abs(rng.normal(0, vol / 2, n)) + vol / 5
    times = pd.date_range(end=end or datetime(2025, 3, 5, 10, tzinfo=timezone.utc), periods=n, freq=freq, tz="UTC")
    df = pd.DataFrame(
        {
            "time": times,
            "open": open_,
            "high": np.maximum(open_, close) + wick,
            "low": np.minimum(open_, close) - wick,
            "close": close,
            "volume": 100.0,
            "complete": True,
        }
    )
    if last_incomplete:
        df.loc[n - 1, "complete"] = False
    return df


class FakeBroker(BrokerInterface):
    """In-memory broker. Records every call so tests can assert what reached the 'exchange'."""

    def __init__(self, now: datetime, equity: float = 10_000.0, instrument: str = "EUR_USD", bid: float = 1.1000, ask: float = 1.1001) -> None:
        self.now = now
        self.equity = equity
        self.currency = "USD"
        self.quotes = {instrument: Quote(instrument, bid, ask, now)}
        self.trades: list[OpenTrade] = []
        self.orders: list[dict] = []
        self.closed: list[str] = []
        self.sl_changes: list[tuple[str, float]] = []
        self._next_id = 100
        self.fail_orders = False
        self.candles: dict[tuple[str, str], pd.DataFrame] = {}

    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        key = (instrument, granularity)
        if key not in self.candles:
            freq = {"M15": "15min", "H1": "h", "H4": "4h"}[granularity]
            self.candles[key] = synthetic_candles(freq=freq, seed=hash(key) % 1000, end=self.now)
        return self.candles[key].tail(count).copy()

    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]:
        return {i: self.quotes[i] for i in instruments}

    async def get_account_summary(self) -> AccountSummary:
        return AccountSummary(self.equity, self.equity, 0.0, 0.0, self.currency, len(self.trades))

    async def get_open_trades(self) -> list[OpenTrade]:
        return list(self.trades)

    async def place_market_order_with_sl_tp(self, instrument, units, stop_loss, take_profit, client_order_id) -> OrderResult:
        if stop_loss is None or take_profit is None:
            raise BrokerError("naked order refused")
        if self.fail_orders:
            raise BrokerError("boom", 500)
        self.orders.append(dict(instrument=instrument, units=units, sl=stop_loss, tp=take_profit, cid=client_order_id))
        self._next_id += 1
        q = self.quotes[instrument]
        px = q.ask if units > 0 else q.bid
        self.trades.append(OpenTrade(str(self._next_id), instrument, units, px, stop_loss, take_profit, client_id=client_order_id, open_time=self.now))
        return OrderResult(str(self._next_id), instrument, units, px, client_order_id)

    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None:
        self.sl_changes.append((trade_id, stop_loss))
        self.trades = [
            OpenTrade(t.trade_id, t.instrument, t.units, t.entry_price, stop_loss if t.trade_id == trade_id else t.stop_loss, t.take_profit, t.unrealized_pnl, t.open_time, t.client_id)
            for t in self.trades
        ]

    async def close_trade(self, trade_id: str) -> CloseResult:
        self.closed.append(trade_id)
        self.trades = [t for t in self.trades if t.trade_id != trade_id]
        return CloseResult(trade_id, 1.1, 12.5)

    async def close_all_trades(self) -> list[CloseResult]:
        return [await self.close_trade(t.trade_id) for t in list(self.trades)]


class FakeHttpResponse:
    def __init__(self, status: int = 200, body: Any = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}

    def json(self) -> Any:
        return self._body


class FakeHttpClient:
    """Scripted HTTP client: pops one scripted outcome per request (response or exception)."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.requests: list[dict] = []

    async def request(self, method, url, params=None, json=None, headers=None):
        self.requests.append({"method": method, "url": url, "params": params, "json": json})
        if not self.script:
            raise AssertionError(f"unscripted request {method} {url}")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
