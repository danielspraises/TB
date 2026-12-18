import numpy as np
import pandas as pd
import pytest

from engine import indicators as ind


def make_ohlc(n=300, seed=1, drift=0.0, vol=0.0005, start=1.1):
    rng = np.random.default_rng(seed)
    close = start + np.cumsum(rng.normal(drift, vol, n))
    open_ = np.concatenate([[start], close[:-1]])
    spread = np.abs(rng.normal(0, vol / 2, n)) + vol / 5
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    return pd.DataFrame(
        {
            "time": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": 100,
            "complete": True,
        }
    )


def test_ema_matches_manual_recursion():
    s = pd.Series([1.0, 2.0, 3.0, 2.5, 2.7, 3.1, 3.3, 3.0, 2.9, 3.2])
    span = 4
    alpha = 2 / (span + 1)
    manual = [s.iloc[0]]
    for x in s.iloc[1:]:
        manual.append(alpha * x + (1 - alpha) * manual[-1])
    got = ind.ema(s, span)
    assert got.iloc[: span - 1].isna().all()
    np.testing.assert_allclose(got.iloc[span - 1 :], manual[span - 1 :])


def test_ema_of_constant_is_constant():
    got = ind.ema(pd.Series([5.0] * 50), 20).dropna()
    np.testing.assert_allclose(got, 5.0)


def test_rsi_extremes_and_bounds():
    up = pd.Series(np.arange(1, 60, dtype=float))
    down = pd.Series(np.arange(60, 1, -1, dtype=float))
    assert ind.rsi(up).iloc[-1] == pytest.approx(100.0)
    assert ind.rsi(down).iloc[-1] == pytest.approx(0.0, abs=1e-9)
    flat = ind.rsi(pd.Series([1.0] * 40)).dropna()
    assert (flat == 50.0).all()
    r = ind.rsi(make_ohlc()["close"]).dropna()
    assert ((r >= 0) & (r <= 100)).all()


def test_rsi_alternating_is_near_50():
    s = pd.Series([1.0, 1.1] * 40)
    assert ind.rsi(s).iloc[-1] == pytest.approx(50.0, abs=3.0)


def test_atr_of_constant_range_bars_equals_range():
    n = 60
    close = pd.Series([1.0] * n)
    high, low = close + 0.5, close - 0.5
    got = ind.atr(high, low, close, 14).dropna()
    np.testing.assert_allclose(got, 1.0)


def test_true_range_uses_gaps():
    high = pd.Series([10.0, 12.0])
    low = pd.Series([9.0, 11.5])
    close = pd.Series([9.5, 11.8])
    tr = ind.true_range(high, low, close)
    assert tr.iloc[0] == pytest.approx(1.0)
    assert tr.iloc[1] == pytest.approx(2.5)  # |high - prev close| beats high-low


def test_macd_identities():
    close = make_ohlc()["close"]
    m = ind.macd(close)
    np.testing.assert_allclose(m["macd"].dropna(), (ind.ema(close, 12) - ind.ema(close, 26)).dropna())
    np.testing.assert_allclose((m["macd_hist"]).dropna(), (m["macd"] - m["macd_signal"]).dropna())


def test_bollinger_against_numpy():
    close = make_ohlc()["close"]
    bb = ind.bollinger(close, 20, 2.0)
    window = close.iloc[100 - 19 : 101].to_numpy()
    assert bb["bb_mid"].iloc[100] == pytest.approx(window.mean())
    assert bb["bb_upper"].iloc[100] == pytest.approx(window.mean() + 2 * window.std(ddof=0))
    assert bb["bb_lower"].iloc[100] == pytest.approx(window.mean() - 2 * window.std(ddof=0))


def test_bollinger_constant_series_collapses():
    bb = ind.bollinger(pd.Series([2.0] * 40)).dropna()
    np.testing.assert_allclose(bb["bb_upper"], bb["bb_lower"])


def test_adx_high_in_trend_low_in_noise():
    trend = ind.compute_indicators(make_ohlc(drift=0.0006, vol=0.0002, seed=3))
    chop = ind.compute_indicators(make_ohlc(drift=0.0, vol=0.0006, seed=4))
    assert trend["adx_14"].iloc[-1] > 30
    assert trend["plus_di"].iloc[-1] > trend["minus_di"].iloc[-1]
    assert chop["adx_14"].iloc[-1] < trend["adx_14"].iloc[-1]
    assert (trend["adx_14"].dropna().between(0, 100)).all()


def test_no_lookahead_indicators_unchanged_by_future_data():
    full = make_ohlc(n=400)
    short = full.iloc[:300]
    a = ind.compute_indicators(short)
    b = ind.compute_indicators(full).iloc[:300]
    cols = [c for c in a.columns if c not in ("time", "complete")]
    for col in cols:
        np.testing.assert_allclose(a[col].to_numpy(dtype=float), b[col].to_numpy(dtype=float), equal_nan=True, err_msg=col)


def test_drop_unclosed_removes_forming_candle():
    df = make_ohlc(n=10)
    df.loc[9, "complete"] = False
    out = ind.drop_unclosed(df)
    assert len(out) == 9
    assert out["complete"].all()


def test_compute_indicators_requires_ohlc():
    with pytest.raises(ValueError):
        ind.compute_indicators(pd.DataFrame({"close": [1, 2, 3]}))


def test_structure_levels_pivots_and_distances():
    # peaks of 1.10 at idx 5 and 1.05 at idx 15; trough of 0.90 at idx 10; price ends near 1.0
    highs = np.full(25, 1.01)
    lows = np.full(25, 0.99)
    highs[5], highs[15] = 1.10, 1.05
    lows[10] = 0.90
    df = pd.DataFrame({"open": 1.0, "high": highs, "low": lows, "close": 1.0})
    s = ind.structure_levels(df, atr_value=0.02, lookback=25, order=3)
    assert s["swing_high"] == pytest.approx(1.05)  # most recent confirmed pivot high
    assert s["resistance"] == pytest.approx(1.05)  # nearest pivot above close
    assert s["support"] == pytest.approx(0.90)
    assert s["dist_resistance_atr"] == pytest.approx((1.05 - 1.0) / 0.02)
    assert s["dist_support_atr"] == pytest.approx((1.0 - 0.90) / 0.02)


def test_structure_levels_last_bars_cannot_be_pivots():
    highs = np.full(20, 1.0)
    highs[-1] = 2.0  # spike on the newest bar: unconfirmed, must not become a swing high
    df = pd.DataFrame({"open": 1.0, "high": highs, "low": 0.9, "close": 1.0})
    s = ind.structure_levels(df, atr_value=0.1, lookback=20, order=3)
    assert s["swing_high"] == pytest.approx(2.0)  # falls back to the window max only when NO pivot exists
    highs2 = np.full(20, 1.0)
    highs2[8] = 1.5
    highs2[-1] = 2.0
    df2 = pd.DataFrame({"open": 1.0, "high": highs2, "low": 0.9, "close": 1.0})
    assert ind.structure_levels(df2, atr_value=0.1, lookback=20, order=3)["swing_high"] == pytest.approx(1.5)


@pytest.mark.parametrize(
    "row,baseline,spread,max_spread,expected",
    [
        ({"atr_14": 0.001, "adx_14": 35, "ema_20": 1.2, "ema_50": 1.1, "close": 1.25}, 0.001, 1.0, 1.5, "TRENDING_UP"),
        ({"atr_14": 0.001, "adx_14": 35, "ema_20": 1.0, "ema_50": 1.1, "close": 0.95}, 0.001, 1.0, 1.5, "TRENDING_DOWN"),
        ({"atr_14": 0.001, "adx_14": 15, "ema_20": 1.2, "ema_50": 1.1, "close": 1.25}, 0.001, 1.0, 1.5, "RANGING"),
        ({"atr_14": 0.003, "adx_14": 35, "ema_20": 1.2, "ema_50": 1.1, "close": 1.25}, 0.001, 1.0, 1.5, "HIGH_VOLATILITY"),
        ({"atr_14": 0.001, "adx_14": 35, "ema_20": 1.2, "ema_50": 1.1, "close": 1.25}, 0.001, 3.0, 1.5, "LOW_LIQUIDITY"),
        ({"atr_14": np.nan, "adx_14": np.nan, "ema_20": np.nan, "ema_50": np.nan, "close": 1.0}, None, 1.0, 1.5, "RANGING"),
    ],
)
def test_classify_regime(row, baseline, spread, max_spread, expected):
    assert ind.classify_regime(pd.Series(row), baseline, spread, max_spread) == expected
