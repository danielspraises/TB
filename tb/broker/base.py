from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

import pandas as pd

from ..models import AccountInfo, Position, Side, SymbolSpec, Tick


class BrokerError(RuntimeError):
    """Raised when the broker rejects or fails a request."""


class Broker(ABC):
    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def shutdown(self) -> None: ...

    @abstractmethod
    def account(self) -> AccountInfo: ...

    @abstractmethod
    def symbol_spec(self, symbol: str) -> SymbolSpec: ...

    @abstractmethod
    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        """Last `count` CLOSED bars (the forming bar is excluded), oldest
        first, indexed by time with open/high/low/close columns."""

    @abstractmethod
    def get_tick(self, symbol: str) -> Tick: ...

    @abstractmethod
    def positions(self) -> list[Position]:
        """Open positions belonging to this bot (filtered by magic number)."""

    @abstractmethod
    def send_market_order(
        self,
        symbol: str,
        side: Side,
        volume: float,
        stop: float,
        take_profit: Optional[float] = None,
        comment: str = "tb",
    ) -> Position: ...

    @abstractmethod
    def modify_stop(self, position: Position, stop: float) -> None: ...

    @abstractmethod
    def close_position(self, position: Position) -> None: ...
