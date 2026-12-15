"""A pretend market for trying the whole bot on any computer, with no broker.

Prices are random (synthetic). It exists to prove the bot, the dashboard and the
buttons work end to end; it says nothing about whether the strategy makes money.
"""

from __future__ import annotations

import threading
from typing import Optional

import pandas as pd

from ..models import AccountInfo, Position, Side
from .mock import MockBroker


class SimBroker(MockBroker):
    def __init__(self, series: dict[str, pd.DataFrame], start_bars: int, equity: float = 10_000.0,
                 spread: float = 0.00012):
        self.full = series
        self.revealed = start_bars
        self.balance = equity
        self.lock = threading.RLock()
        super().__init__({k: v.iloc[:start_bars] for k, v in series.items()}, equity, spread)
        self.closed_trades: list[tuple[str, float]] = []

    # --- pretend time passes: one new closed bar for every pair --------------
    def advance(self) -> bool:
        with self.lock:
            if self.revealed >= min(len(v) for v in self.full.values()):
                return False
            bar_i = self.revealed
            self.revealed += 1
            for sym, df in self.full.items():
                bar = df.iloc[bar_i]
                self._apply_stops(sym, bar)
            self.candles = {k: v.iloc[: self.revealed] for k, v in self.full.items()}
            return True

    def _pnl(self, p: Position, exit_price: float) -> float:
        spec = self.symbol_spec(p.symbol)
        move = (exit_price - p.entry) * p.side.sign
        return move / spec.tick_size * spec.tick_value * p.volume

    def _apply_stops(self, sym: str, bar) -> None:
        for p in [x for x in self._positions if x.symbol == sym]:
            hit = bar["low"] <= p.stop if p.side is Side.LONG else bar["high"] >= p.stop
            if hit:
                exit_price = min(p.stop, bar["open"]) if p.side is Side.LONG else max(p.stop, bar["open"])
                self._book(p, exit_price)

    def _book(self, p: Position, price: float) -> None:
        pnl = self._pnl(p, price)
        self.balance += pnl
        self.closed_trades.append((p.symbol, pnl))
        self._positions = [x for x in self._positions if x.ticket != p.ticket]

    def account(self) -> AccountInfo:
        with self.lock:
            floating = 0.0
            for p in self._positions:
                last = float(self.candles[p.symbol]["close"].iloc[-1])
                floating += self._pnl(p, last)
            return AccountInfo(equity=self.balance + floating, balance=self.balance,
                               is_demo=True, simulated=True)

    def close_position(self, position: Position) -> None:
        with self.lock:
            last = float(self.candles[position.symbol]["close"].iloc[-1])
            self._book(position, last)

    # thread-safe reads/writes used by the bot loop
    def get_candles(self, symbol, timeframe, count):
        with self.lock:
            return super().get_candles(symbol, timeframe, count)

    def positions(self):
        with self.lock:
            return super().positions()

    def send_market_order(self, *a, **k):
        with self.lock:
            return super().send_market_order(*a, **k)
