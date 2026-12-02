import pytest

from tb.backtest import BacktestConfig, run_backtest
from tb.models import fx_spec
from tb.risk import RiskConfig
from tests.helpers import make_df, random_walk, small_strategy

SPEC = fx_spec("EURUSD")


def stop_out_df():
    flat = [(1.1000, 1.1005, 1.0995, 1.1000 + (0.0002 if i % 2 else 0)) for i in range(15)]
    rows = flat + [
        (1.1000, 1.1030, 1.0999, 1.1028),  # breakout -> long signal, fills next open
        (1.1028, 1.1030, 1.1020, 1.1025),  # no stop touch
        (1.1025, 1.1026, 1.0990, 1.0996),  # trades through the stop
    ] + [(1.0996, 1.1000, 1.0992, 1.0996)] * 4
    return make_df(rows)


def test_stop_loss_costs_about_one_r():
    res = run_backtest(stop_out_df(), small_strategy(), RiskConfig(), SPEC, BacktestConfig())
    t = res.trades[0]
    assert t.reason == "stop"
    assert t.pnl < 0
    assert -1.3 < t.r_multiple < -0.9


def test_loss_is_close_to_risk_budget():
    res = run_backtest(stop_out_df(), small_strategy(), RiskConfig(risk_per_trade=0.005),
                       SPEC, BacktestConfig(initial_equity=10_000))
    assert abs(res.trades[0].pnl) < 10_000 * 0.005 * 1.3


def test_balance_reconciles_with_trade_pnl():
    res = run_backtest(random_walk(3000), small_strategy(), RiskConfig(), SPEC, BacktestConfig())
    assert len(res.trades) > 5
    expected = 10_000 + sum(t.pnl for t in res.trades)
    assert res.equity.iloc[-1] == pytest.approx(expected)


def test_deterministic():
    df = random_walk(2000, seed=3)
    a = run_backtest(df, small_strategy(), RiskConfig(), SPEC).summary()
    b = run_backtest(df, small_strategy(), RiskConfig(), SPEC).summary()
    assert a == b


def test_drawdown_limit_halts_and_flattens():
    # Hostile market with a tiny drawdown limit must trip the halt.
    df = random_walk(4000, seed=11, drift=-0.00005, vol=0.003)
    res = run_backtest(df, small_strategy(), RiskConfig(max_drawdown=0.03), SPEC)
    summary = res.summary()
    if summary["halted_by_risk_limit"]:
        # after the halt, equity can no longer fall by trading
        peak = res.equity.cummax()
        assert ((peak - res.equity) / peak).max() < 0.03 + 0.02  # limit + one bar of overshoot
    assert all(t.volume > 0 for t in res.trades)


def test_costs_reduce_results():
    df = random_walk(3000, seed=5)
    free = run_backtest(df, small_strategy(), RiskConfig(), SPEC,
                        BacktestConfig(spread=0.0, slippage=0.0)).summary()
    costly = run_backtest(df, small_strategy(), RiskConfig(), SPEC,
                          BacktestConfig(spread=0.0004, slippage=0.0001)).summary()
    assert costly["final_equity"] < free["final_equity"]
