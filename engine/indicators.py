"""Deterministic indicators: pure vectorised pandas/numpy, computed on CLOSED candles only.

Every indicator at row *i* depends only on rows <= i (no lookahead). `drop_unclosed`
removes the still-forming candle before anything is computed.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

REGIMES = ("TRENDING_UP", "TRENDING_DOWN", "RANGING", "HIGH_VOLATILITY", "LOW_LIQUIDITY")


def drop_unclosed(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only completed candles (uses the `complete` column when present)."""
    if "complete" in df.columns:
        df = df[df["complete"].astype(bool)]
    return df.reset_index(drop=True)


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False, min_periods=span).mean()


def _wilder(series: pd.Series, n: int) -> pd.Series:
    """Wilder smoothing (RMA): EMA with alpha = 1/n."""
    return series.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain, avg_loss = _wilder(gain, n), _wilder(loss, n)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    out = out.mask((avg_loss == 0.0) & (avg_gain > 0.0), 100.0)
    out = out.mask((avg_loss == 0.0) & (avg_gain == 0.0), 50.0)
    return out.where(avg_gain.notna() & avg_loss.notna())


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return pd.DataFrame({"macd": line, "macd_signal": sig, "macd_hist": line - sig})


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    return pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.Series:
    return _wilder(true_range(high, low, close), n)


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    mid = close.rolling(n, min_periods=n).mean()
    std = close.rolling(n, min_periods=n).std(ddof=0)  # population std, the usual BB definition
    return pd.DataFrame({"bb_mid": mid, "bb_upper": mid + k * std, "bb_lower": mid - k * std})


def adx(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.DataFrame:
    up = high.diff()
    down = -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=high.index).where(up.notna())
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=high.index).where(down.notna())
    atr_n = _wilder(true_range(high, low, close), n)
    plus_di = 100.0 * _wilder(plus_dm, n) / atr_n
    minus_di = 100.0 * _wilder(minus_dm, n) / atr_n
    dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di)).replace([np.inf, -np.inf], np.nan)
    return pd.DataFrame({"plus_di": plus_di, "minus_di": minus_di, "adx_14": _wilder(dx, n)})


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of `df` (closed candles, ascending) with all indicator columns added."""
    required = {"open", "high", "low", "close"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"missing candle columns: {sorted(missing)}")
    out = df.copy().reset_index(drop=True)
    c, h, l = out["close"], out["high"], out["low"]
    out["ema_20"], out["ema_50"], out["ema_200"] = ema(c, 20), ema(c, 50), ema(c, 200)
    out["rsi_14"] = rsi(c, 14)
    out = out.join(macd(c, 12, 26, 9))
    out["atr_14"] = atr(h, l, c, 14)
    out = out.join(bollinger(c, 20, 2.0))
    out = out.join(adx(h, l, c, 14))
    return out


# --------------------------------------------------------------------------- structure
def structure_levels(df: pd.DataFrame, atr_value: float | None, lookback: int = 100, order: int = 3) -> dict:
    """Swing high/low and nearest support/resistance (in ATR multiples) from closed candles.

    A pivot high at bar i needs `order` lower highs on each side, so it is only confirmed
    `order` bars later; the last `order` bars can never be pivots (no lookahead).
    """
    window = df.tail(lookback).reset_index(drop=True)
    highs, lows = window["high"].to_numpy(), window["low"].to_numpy()
    close = float(window["close"].iloc[-1])
    pivot_highs: list[float] = []
    pivot_lows: list[float] = []
    for i in range(order, len(window) - order):
        seg_h, seg_l = highs[i - order : i + order + 1], lows[i - order : i + order + 1]
        if highs[i] == seg_h.max() and (seg_h == highs[i]).sum() == 1:
            pivot_highs.append(float(highs[i]))
        if lows[i] == seg_l.min() and (seg_l == lows[i]).sum() == 1:
            pivot_lows.append(float(lows[i]))

    swing_high = pivot_highs[-1] if pivot_highs else float(highs.max())
    swing_low = pivot_lows[-1] if pivot_lows else float(lows.min())
    above = [p for p in pivot_highs if p > close]
    below = [p for p in pivot_lows if p < close]
    resistance = min(above) if above else float(highs.max())
    support = max(below) if below else float(lows.min())

    def _dist(level: float, sign: int) -> float | None:
        if not atr_value or not np.isfinite(atr_value) or atr_value <= 0:
            return None
        return max(0.0, sign * (level - close) / atr_value)

    return {
        "swing_high": swing_high,
        "swing_low": swing_low,
        "resistance": resistance,
        "support": support,
        "dist_resistance_atr": _dist(resistance, 1),
        "dist_support_atr": _dist(support, -1),
    }


# --------------------------------------------------------------------------- regime
def _finite(x) -> bool:
    return x is not None and bool(np.isfinite(x))


def classify_regime(
    latest: pd.Series,
    atr_baseline: float | None,
    spread_pips: float | None = None,
    max_spread_pips: float | None = None,
    adx_trend: float = 25.0,
    hv_mult: float = 2.0,
) -> str:
    """Label the market. Order matters: liquidity first, then volatility, then trend."""
    if spread_pips is not None and max_spread_pips is not None and spread_pips > max_spread_pips:
        return "LOW_LIQUIDITY"
    atr_now = latest.get("atr_14")
    if _finite(atr_now) and _finite(atr_baseline) and atr_baseline and atr_now > hv_mult * atr_baseline:
        return "HIGH_VOLATILITY"
    adx_now = latest.get("adx_14")
    if not _finite(adx_now) or adx_now < adx_trend:
        return "RANGING"
    ema20, ema50, close = latest.get("ema_20"), latest.get("ema_50"), latest.get("close")
    if not (_finite(ema20) and _finite(ema50) and _finite(close)):
        return "RANGING"
    if ema20 > ema50 and close > ema50:
        return "TRENDING_UP"
    if ema20 < ema50 and close < ema50:
        return "TRENDING_DOWN"
    return "RANGING"


def atr_baseline(df_ind: pd.DataFrame, window: int = 100) -> float | None:
    """Median ATR over the recent window, used as the 'normal volatility' reference."""
    s = df_ind["atr_14"].dropna().tail(window)
    return float(s.median()) if len(s) >= 20 else None
