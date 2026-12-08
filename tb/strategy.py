"""Trend-following breakout strategy with optional auto (regime-aware) mode.

Long when a closed bar breaks above the prior N-bar high while price is above
the long EMA; short is the mirror image. The initial stop and the trailing
stop are ATR-based. The same code path serves the backtester and the live bot:
`prepare` computes indicators causally, `signal_at(prep, j)` only looks at
row j and earlier.

Manual mode (auto=None): signals use exactly the configured numbers.
Auto mode: a regime filter skips ranging markets and scales risk down in
transition or volatile markets (see regime.py).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Optional

import pandas as pd

from .indicators import adx, atr, donchian_high, donchian_low, ema
from .models import Side, Signal
from .regime import AutoParams, Regime, classify, risk_multiplier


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
    def __init__(
        self,
        params: Optional[TrendBreakoutParams] = None,
        auto: Optional[AutoParams] = None,
    ):
        self.p = params or TrendBreakoutParams()
        self.auto = auto

    @property
    def mode(self) -> str:
        return "auto" if self.auto else "manual"

    @property
    def warmup(self) -> int:
        """Bars needed before the first valid signal."""
        p = self.p
        need = max(p.ema_period, p.breakout_period + 1, p.atr_period) + 2
        if self.auto:
            # ADX is a double-smoothed average; give it ~10 periods to converge.
            need = max(need, self.auto.vol_window + p.atr_period, 10 * self.auto.adx_period)
        return need

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        p = self.p
        out = df.copy()
        out["ema"] = ema(df["close"], p.ema_period)
        out["atr"] = atr(df, p.atr_period)
        out["dc_high"] = donchian_high(df, p.breakout_period)
        out["dc_low"] = donchian_low(df, p.breakout_period)
        if self.auto:
            a = self.auto
            out["adx"] = adx(df, a.adx_period)
            median_atr = out["atr"].rolling(a.vol_window, min_periods=a.vol_window).median()
            out["vol_ratio"] = out["atr"] / median_atr
        return out

    def regime_at(self, prep: pd.DataFrame, j: int) -> Optional[Regime]:
        if not self.auto or j < 0 or j >= len(prep):
            return None
        row = prep.iloc[j]
        return classify(float(row["adx"]), float(row["vol_ratio"]), self.auto)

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

        signal: Optional[Signal] = None
        if close > row["dc_high"] and close > row["ema"]:
            tp = close + p.take_profit_r * dist if p.take_profit_r > 0 else None
            signal = Signal(Side.LONG, close - dist, a, tp, "breakout above trend")
        elif p.allow_short and close < row["dc_low"] and close < row["ema"]:
            tp = close - p.take_profit_r * dist if p.take_profit_r > 0 else None
            signal = Signal(Side.SHORT, close + dist, a, tp, "breakdown below trend")
        if signal is None or not self.auto:
            return signal

        regime = self.regime_at(prep, j)
        if regime is None:  # indicators not warmed up: stay out
            return None
        mult = risk_multiplier(regime, self.auto)
        if mult <= 0:
            return None
        return dataclasses.replace(signal, risk_multiplier=mult, regime=regime.value)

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
