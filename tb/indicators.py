"""Causal indicators: the value at row i only uses rows <= i."""

from __future__ import annotations

import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def atr(df: pd.DataFrame, period: int) -> pd.Series:
    """Wilder's average true range."""
    prev_close = df["close"].shift(1)
    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def donchian_high(df: pd.DataFrame, period: int) -> pd.Series:
    """Highest high of the previous `period` bars (excludes the current bar)."""
    return df["high"].rolling(period).max().shift(1)


def donchian_low(df: pd.DataFrame, period: int) -> pd.Series:
    """Lowest low of the previous `period` bars (excludes the current bar)."""
    return df["low"].rolling(period).min().shift(1)
