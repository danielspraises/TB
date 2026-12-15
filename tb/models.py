from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


@dataclass(frozen=True)
class SymbolSpec:
    """Contract details needed for position sizing."""

    symbol: str
    tick_size: float
    tick_value: float  # account-currency value of one tick for 1.0 lot
    volume_min: float = 0.01
    volume_step: float = 0.01
    volume_max: float = 100.0
    digits: int = 5

    @property
    def base(self) -> str:
        return self.symbol[:3]

    @property
    def quote(self) -> str:
        return self.symbol[3:6]


def fx_spec(symbol: str, tick_value: Optional[float] = None) -> SymbolSpec:
    """Approximate spec for backtests (standard 100k lot, USD account).

    tick_value is exact for USD-quoted pairs on a USD account. For JPY pairs
    the default (0.65) is a rough figure; pass a real value if it matters.
    Live trading reads the true spec from the broker instead.
    """
    symbol = symbol.upper()
    jpy = symbol.endswith("JPY")
    return SymbolSpec(
        symbol=symbol,
        tick_size=0.001 if jpy else 0.00001,
        tick_value=tick_value if tick_value is not None else (0.65 if jpy else 1.0),
        digits=3 if jpy else 5,
    )


@dataclass(frozen=True)
class Signal:
    side: Side
    stop: float
    atr: float
    take_profit: Optional[float] = None
    reason: str = ""
    risk_multiplier: float = 1.0  # auto mode scales risk down; never above 1.0
    regime: str = ""


@dataclass
class Position:
    ticket: int | str
    symbol: str
    side: Side
    volume: float
    entry: float
    stop: float
    take_profit: Optional[float] = None
    opened_at: Optional[datetime] = None


@dataclass(frozen=True)
class AccountInfo:
    equity: float
    balance: float
    currency: str = "USD"
    is_demo: bool = True
    simulated: bool = False


@dataclass(frozen=True)
class Tick:
    bid: float
    ask: float
    time: Optional[datetime] = None
