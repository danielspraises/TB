"""Multi-timeframe snapshot builder + regime labelling.

Turns raw candles + a live quote into the compact, typed `MarketSnapshot` that Claude
reasons over. All numbers are computed here; Claude never does indicator math.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pandas as pd

from agent.schemas import MarketSnapshot, TimeframeFeatures
from brokers.base import BrokerInterface
from engine import indicators as ind
from engine.risk_gate import PairSpec

TIMEFRAMES = ("M15", "H1", "H4")
PRIMARY_TF = "H1"
BIAS_TF = "H4"
MIN_CLOSED_CANDLES = 220  # EMA_200 needs 200 + warm-up


def _f(x) -> float | None:
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def features_from_candles(
    candles: pd.DataFrame,
    timeframe: str,
    spread_pips: float | None = None,
    max_spread_pips: float | None = None,
) -> TimeframeFeatures:
    """Closed-candle features for one timeframe. Raises ValueError if there is too little data."""
    closed = ind.drop_unclosed(candles)
    if len(closed) < MIN_CLOSED_CANDLES:
        raise ValueError(f"{timeframe}: only {len(closed)} closed candles, need {MIN_CLOSED_CANDLES}")
    df = ind.compute_indicators(closed)
    last = df.iloc[-1]
    atr_now = _f(last["atr_14"])
    levels = ind.structure_levels(df, atr_now)
    regime = ind.classify_regime(last, ind.atr_baseline(df), spread_pips, max_spread_pips)
    return TimeframeFeatures(
        timeframe=timeframe,
        candle_time=pd.Timestamp(last["time"]).to_pydatetime() if "time" in df.columns else datetime.now(timezone.utc),
        close=float(last["close"]),
        ema_20=_f(last["ema_20"]),
        ema_50=_f(last["ema_50"]),
        ema_200=_f(last["ema_200"]),
        adx_14=_f(last["adx_14"]),
        rsi_14=_f(last["rsi_14"]),
        macd=_f(last["macd"]),
        macd_signal=_f(last["macd_signal"]),
        macd_hist=_f(last["macd_hist"]),
        atr_14=atr_now,
        bb_upper=_f(last["bb_upper"]),
        bb_mid=_f(last["bb_mid"]),
        bb_lower=_f(last["bb_lower"]),
        swing_high=_f(levels["swing_high"]),
        swing_low=_f(levels["swing_low"]),
        dist_resistance_atr=_f(levels["dist_resistance_atr"]),
        dist_support_atr=_f(levels["dist_support_atr"]),
        regime=regime,
    )


def htf_bias(f: TimeframeFeatures | None) -> str:
    """Higher-timeframe bias from H4 trend structure."""
    if f is None or f.ema_20 is None or f.ema_50 is None:
        return "NEUTRAL"
    if f.ema_20 > f.ema_50 and f.close > f.ema_50:
        return "BULLISH"
    if f.ema_20 < f.ema_50 and f.close < f.ema_50:
        return "BEARISH"
    return "NEUTRAL"


async def build_timeframe_features(
    broker: BrokerInterface, pair: PairSpec, timeframe: str, spread_pips: float | None = None
) -> TimeframeFeatures:
    candles = await broker.get_candles(pair.instrument, timeframe, 400)
    return features_from_candles(candles, timeframe, spread_pips, pair.max_spread_pips)


async def build_snapshot(
    broker: BrokerInterface, pair: PairSpec, now: datetime | None = None
) -> MarketSnapshot:
    now = now or datetime.now(timezone.utc)
    quotes = await broker.get_pricing([pair.instrument])
    quote = quotes[pair.instrument]
    spread = quote.spread_pips(pair.pip_size)

    timeframes: dict[str, TimeframeFeatures] = {}
    for tf in TIMEFRAMES:
        timeframes[tf] = await build_timeframe_features(broker, pair, tf, spread)

    primary = timeframes[PRIMARY_TF]
    return MarketSnapshot(
        instrument=pair.instrument,
        as_of=now,
        quote_time=quote.time,
        bid=quote.bid,
        ask=quote.ask,
        spread_pips=round(spread, 3),
        regime=primary.regime,
        htf_bias=htf_bias(timeframes.get(BIAS_TF)),
        timeframes=timeframes,
    )
