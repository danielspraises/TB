"""In-memory broker for tests and dry runs of the bot loop."""

from __future__ import annotations

import itertools
from typing import Optional

import pandas as pd

from ..models import AccountInfo, Position, Side, SymbolSpec, Tick, fx_spec
from .base import Broker, BrokerError


class MockBroker(Broker):
    def __init__(
        self,
        candles: dict[str, pd.DataFrame],
        equity: float = 10_000.0,
        spread: float = 0.00012,
    ):
        self.candles = candles
        self.equity = equity
        self.spread = spread
        self._positions: list[Position] = []
        self._tickets = itertools.count(1)
        self.orders_sent = 0
        self.connected = False

    def connect(self) -> None:
        self.connected = True

    def shutdown(self) -> None:
        self.connected = False

    def account(self) -> AccountInfo:
        return AccountInfo(equity=self.equity, balance=self.equity, is_demo=True)

    def symbol_spec(self, symbol: str) -> SymbolSpec:
        return fx_spec(symbol)

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        if symbol not in self.candles:
            raise BrokerError(f"no data for {symbol}")
        return self.candles[symbol].iloc[-count:]

    def get_tick(self, symbol: str) -> Tick:
        last = float(self.candles[symbol]["close"].iloc[-1])
        return Tick(bid=last, ask=last + self.spread)

    def positions(self) -> list[Position]:
        return list(self._positions)

    def send_market_order(
        self,
        symbol: str,
        side: Side,
        volume: float,
        stop: float,
        take_profit: Optional[float] = None,
        comment: str = "tb",
    ) -> Position:
        tick = self.get_tick(symbol)
        entry = tick.ask if side is Side.LONG else tick.bid
        pos = Position(next(self._tickets), symbol, side, volume, entry, stop, take_profit)
        self._positions.append(pos)
        self.orders_sent += 1
        return pos

    def modify_stop(self, position: Position, stop: float) -> None:
        position.stop = stop

    def close_position(self, position: Position) -> None:
        self._positions = [p for p in self._positions if p.ticket != position.ticket]
