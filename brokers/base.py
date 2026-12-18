"""Broker abstraction: shared data types and the abstract BrokerInterface.

Only stdlib + pandas are imported here so every layer can depend on it.
Sign convention for units: positive = long, negative = short.
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pandas as pd

CANDLE_COLUMNS = ["time", "open", "high", "low", "close", "volume", "complete"]


def pip_size_for(instrument: str) -> float:
    """Fallback pip size when no PairSpec is at hand (JPY quote = 0.01)."""
    return 0.01 if instrument.endswith("_JPY") else 0.0001


def deterministic_client_id(instrument: str, side: str, signal_time: str, proposal_fingerprint: str) -> str:
    """Stable id for an order intent.

    The same trading decision (same pair, side, signal candle and proposal) always
    yields the same id, so a retried request can never create a second fill.
    """
    raw = f"{instrument}|{side}|{signal_time}|{proposal_fingerprint}"
    return "fx-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Quote:
    instrument: str
    bid: float
    ask: float
    time: datetime  # timezone-aware UTC
    tradeable: bool = True

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    def spread_pips(self, pip_size: float) -> float:
        return (self.ask - self.bid) / pip_size


@dataclass(frozen=True)
class AccountSummary:
    balance: float
    equity: float  # NAV: balance + unrealized PnL
    unrealized_pnl: float
    margin_used: float
    currency: str
    open_trade_count: int = 0


@dataclass(frozen=True)
class OpenTrade:
    trade_id: str
    instrument: str
    units: float  # signed
    entry_price: float
    stop_loss: float | None
    take_profit: float | None
    unrealized_pnl: float = 0.0
    open_time: datetime | None = None
    client_id: str | None = None

    @property
    def side(self) -> str:
        return "LONG" if self.units > 0 else "SHORT"


@dataclass(frozen=True)
class OrderResult:
    trade_id: str
    instrument: str
    units: float
    fill_price: float
    client_order_id: str
    duplicate: bool = False  # True when an earlier identical order was found instead of re-sending


@dataclass(frozen=True)
class CloseResult:
    trade_id: str
    close_price: float | None
    realized_pnl: float | None


@dataclass
class BrokerError(Exception):
    message: str
    status: int | None = None
    payload: Any = field(default=None, repr=False)

    def __str__(self) -> str:
        return f"{self.message} (status={self.status})"


class BrokerInterface(ABC):
    """Everything the rest of the system may ask of a broker."""

    @abstractmethod
    async def get_candles(self, instrument: str, granularity: str, count: int = 400) -> pd.DataFrame:
        """DataFrame with CANDLE_COLUMNS, ascending, UTC. `complete` marks closed candles."""

    @abstractmethod
    async def get_pricing(self, instruments: list[str]) -> dict[str, Quote]: ...

    @abstractmethod
    async def get_account_summary(self) -> AccountSummary: ...

    @abstractmethod
    async def get_open_trades(self) -> list[OpenTrade]: ...

    @abstractmethod
    async def place_market_order_with_sl_tp(
        self,
        instrument: str,
        units: float,
        stop_loss: float,
        take_profit: float,
        client_order_id: str,
    ) -> OrderResult:
        """Must refuse to send anything without both a stop loss and a take profit."""

    @abstractmethod
    async def modify_trade_sl(self, trade_id: str, stop_loss: float) -> None: ...

    @abstractmethod
    async def close_trade(self, trade_id: str) -> CloseResult: ...

    @abstractmethod
    async def close_all_trades(self) -> list[CloseResult]: ...

    async def aclose(self) -> None:  # optional hook
        return None
