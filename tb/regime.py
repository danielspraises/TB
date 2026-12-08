"""Market regime detection for auto mode.

Trend-following makes money in trends and bleeds in chop, so auto mode
classifies each closed bar and either stands aside or scales risk DOWN.
It never scales risk above the configured risk_per_trade.

Regimes (all inputs are causal, using only bars up to the current one):
  trending    ADX >= adx_trend            -> full risk
  transition  adx_range <= ADX < adx_trend -> reduced risk
  ranging     ADX < adx_range             -> no new trades
  volatile    ATR > vol_spike x its recent median -> reduced risk

Known trade-off: ADX lags, so the first bars of a fresh breakout out of a
range are skipped or traded at reduced size. That is deliberate: it avoids
many false breakouts at the cost of some late entries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum


class Regime(str, Enum):
    TRENDING = "trending"
    TRANSITION = "transition"
    RANGING = "ranging"
    VOLATILE = "volatile"


@dataclass(frozen=True)
class AutoParams:
    adx_period: int = 14
    adx_trend: float = 25.0
    adx_range: float = 20.0
    vol_window: int = 100
    vol_spike: float = 2.5
    transition_risk: float = 0.5   # multiplier on risk_per_trade, capped at 1.0
    volatile_risk: float = 0.5


def classify(adx_value: float, vol_ratio: float, p: AutoParams) -> Regime | None:
    """Returns None while indicators are still warming up."""
    if math.isnan(adx_value) or math.isnan(vol_ratio):
        return None
    if vol_ratio >= p.vol_spike:
        return Regime.VOLATILE
    if adx_value >= p.adx_trend:
        return Regime.TRENDING
    if adx_value >= p.adx_range:
        return Regime.TRANSITION
    return Regime.RANGING


def risk_multiplier(regime: Regime, p: AutoParams) -> float:
    """0.0 means do not open new trades. Never above 1.0."""
    table = {
        Regime.TRENDING: 1.0,
        Regime.TRANSITION: p.transition_risk,
        Regime.VOLATILE: p.volatile_risk,
        Regime.RANGING: 0.0,
    }
    return max(0.0, min(1.0, table[regime]))
