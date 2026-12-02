import numpy as np

from tb.models import Side
from tests.helpers import make_df, random_walk, small_strategy


def test_indicators_have_no_lookahead():
    """Indicators at row k must be identical whether or not later bars exist."""
    df = random_walk(400)
    strat = small_strategy()
    full = strat.prepare(df)
    for k in (50, 123, 300):
        part = strat.prepare(df.iloc[: k + 1])
        for col in ("ema", "atr", "dc_high", "dc_low"):
            assert np.isclose(part[col].iloc[-1], full[col].iloc[k], equal_nan=True), (col, k)


def test_long_breakout_signal_and_stop_below_entry():
    flat = [(1.1000, 1.1005, 1.0995, 1.1000 + (0.0002 if i % 2 else 0)) for i in range(15)]
    df = make_df(flat + [(1.1000, 1.1030, 1.0999, 1.1028)])
    strat = small_strategy()
    prep = strat.prepare(df)
    sig = strat.signal_at(prep, len(df) - 1)
    assert sig is not None and sig.side is Side.LONG
    assert sig.stop < 1.1028


def test_no_signal_without_breakout():
    flat = [(1.1000, 1.1005, 1.0995, 1.1000) for _ in range(30)]
    df = make_df(flat)
    strat = small_strategy()
    prep = strat.prepare(df)
    assert all(strat.signal_at(prep, j) is None for j in range(len(df)))


def test_trailing_stop_only_ratchets_in_favour():
    df = random_walk(300)
    strat = small_strategy()
    prep = strat.prepare(df)
    stop = prep["close"].iloc[50] - 0.01
    for j in range(51, 250):
        new = strat.trail_stop(prep, j, Side.LONG, stop)
        assert new >= stop
        stop = new
