import numpy as np
import pandas as pd

from tb.strategy import TrendBreakout, TrendBreakoutParams

SMALL = TrendBreakoutParams(ema_period=3, breakout_period=3, atr_period=3,
                            stop_atr=2.0, trail_atr=3.0)


def small_strategy() -> TrendBreakout:
    return TrendBreakout(SMALL)


def make_df(rows, start="2024-01-01 00:00", freq="4h") -> pd.DataFrame:
    """rows: list of (open, high, low, close)."""
    idx = pd.date_range(start, periods=len(rows), freq=freq)
    return pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close"])


def random_walk(n=3000, seed=7, drift=0.00002, vol=0.0012, start=1.10) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start + np.cumsum(rng.normal(drift, vol, n))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) + np.abs(rng.normal(0, vol / 2, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0, vol / 2, n))
    idx = pd.date_range("2020-01-01", periods=n, freq="4h")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)
