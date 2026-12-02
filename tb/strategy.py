"""Trend-following breakout strategy.

Long when a closed bar breaks above the prior N-bar high while price is above
the long EMA; short is the mirror image. The initial stop and the trailing
stop are ATR-based. The same code path serves the backtester and the live bot:
`prepare` computes indicators causally, `signal_at(prep, j)` only looks at
row j and earlier.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd

from .indicators import atr, donchian_high, donchian_low, ema
from .models import Side, Signal


@dataclass(frozen=True)
class TrendBreakoutParams:
    ema_period: int = 200
    breakout_period: int = 20
    atr_period: int = 14
    stop_atr: float = 2.0
    trail_atr: float = 3.0
    take_profit_r: float = 0.0  # 0 = disabled
    allow_short: bool = True


class TrendBreakout:
    def __init__(self, params: Optional[TrendBreakoutParams] = None):
        self.p = params or TrendBreakoutParams()

    @property
    def warmup(self) -> int:
        """Bars needed before the first valid signal."""
        p = self.p
        return max(p.ema_period, p.breakout_period + 1, p.atr_period) + 2

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        p = self.p
        out = df.copy()
        out["ema"] = ema(df["close"], p.ema_period)
        out["atr"] = atr(df, p.atr_period)
        out["dc_high"] = donchian_high(df, p.breakout_period)
        out["dc_low"] = donchian_low(df, p.breakout_period)
        return out

    def signal_at(self, prep: pd.DataFrame, j: int) -> Optional[Signal]:
        if j < 0 or j >= len(prep):
            return None
        row = prep.iloc[j]
        values = (row["ema"], row["atr"], row["dc_high"], row["dc_low"])
        if any(pd.isna(v) for v in values) or row["atr"] <= 0:
            return None

        p = self.p
        close, a = float(row["close"]), float(row["atr"])
        dist = p.stop_atr * a

        if close > row["dc_high"] and close > row["ema"]:
            tp = close + p.take_profit_r * dist if p.take_profit_r > 0 else None
            return Signal(Side.LONG, close - dist, a, tp, "breakout above trend")
        if p.allow_short and close < row["dc_low"] and close < row["ema"]:
            tp = close - p.take_profit_r * dist if p.take_profit_r > 0 else None
            return Signal(Side.SHORT, close + dist, a, tp, "breakdown below trend")
        return None

    def trail_stop(
        self, prep: pd.DataFrame, j: int, side: Side, current_stop: float
    ) -> float:
        """Ratchet the stop in the trade's favour only; never loosen it."""
        row = prep.iloc[j]
        if pd.isna(row["atr"]):
            return current_stop
        dist = self.p.trail_atr * float(row["atr"])
        close = float(row["close"])
        if side is Side.LONG:
            return max(current_stop, close - dist)
        return min(current_stop, close + dist)
