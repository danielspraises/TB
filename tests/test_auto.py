import numpy as np
import pandas as pd
import pytest

from tb.backtest import run_backtest
from tb.config import ConfigError, load_settings
from tb.indicators import adx
from tb.models import Side, fx_spec
from tb.regime import AutoParams, Regime, classify, risk_multiplier
from tb.risk import RiskConfig, RiskManager
from tb.strategy import TrendBreakout, TrendBreakoutParams
from tb.wizard import RISK_LEVELS, Answers, render_config
from tests.helpers import make_df, random_walk

SPEC = fx_spec("EURUSD")
P = TrendBreakoutParams(ema_period=20, breakout_period=10, atr_period=10)
A = AutoParams(adx_period=10, vol_window=30)


def trending(n=400, step=0.0006, noise=0.0002, seed=1):
    rng = np.random.default_rng(seed)
    close = 1.10 + np.cumsum(np.full(n, step) + rng.normal(0, noise, n))
    open_ = np.concatenate([[1.10], close[:-1]])
    idx = pd.date_range("2022-01-01", periods=n, freq="4h")
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + 0.0002,
                         "low": np.minimum(open_, close) - 0.0002, "close": close}, index=idx)


def ranging(n=1500, seed=2):
    """Noisy mean-reverting (Ornstein-Uhlenbeck) series: a realistic range."""
    rng = np.random.default_rng(seed)
    x = np.zeros(n)
    for i in range(1, n):
        x[i] = x[i - 1] * 0.85 + rng.normal(0, 0.0006)
    close = 1.10 + x
    open_ = np.concatenate([[1.10], close[:-1]])
    idx = pd.date_range("2022-01-01", periods=n, freq="4h")
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + 0.0002,
                         "low": np.minimum(open_, close) - 0.0002, "close": close}, index=idx)


def test_adx_separates_trend_from_range():
    assert adx(trending(), 10).iloc[-1] > 25
    in_range = adx(ranging(), 14).dropna()
    assert in_range.mean() < 20
    assert (in_range < 20).mean() > 0.6  # mostly classified as ranging


def test_adx_matches_wilder_reference_after_warmup():
    """Independent loop implementation; they converge once seeding washes out."""
    df = random_walk(800, seed=4)
    h, l, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    n, N = 14, len(df)
    tr, pdm, mdm = np.zeros(N), np.zeros(N), np.zeros(N)
    tr[0] = h[0] - l[0]
    for i in range(1, N):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0
        mdm[i] = dn if (dn > up and dn > 0) else 0

    def smooth(x):
        out = np.zeros(N)
        out[0] = x[0]
        for i in range(1, N):
            out[i] = out[i - 1] * (1 - 1 / n) + x[i] / n
        return out

    a = smooth(tr)
    p, m = 100 * smooth(pdm) / a, 100 * smooth(mdm) / a
    with np.errstate(invalid="ignore", divide="ignore"):
        dx = 100 * abs(p - m) / (p + m)
    ref = np.full(N, np.nan)
    ref[n] = dx[n]
    for i in range(n + 1, N):
        ref[i] = ref[i - 1] * (1 - 1 / n) + dx[i] / n
    mine = adx(df, n).to_numpy()
    assert np.allclose(mine[300:], ref[300:], atol=1e-3)


def test_adx_has_no_lookahead():
    df = trending(300)
    full = adx(df, 10)
    for k in (60, 150, 250):
        assert np.isclose(adx(df.iloc[: k + 1], 10).iloc[-1], full.iloc[k])


def test_classify_and_multipliers():
    p = AutoParams()
    assert classify(30, 1.0, p) is Regime.TRENDING
    assert classify(22, 1.0, p) is Regime.TRANSITION
    assert classify(12, 1.0, p) is Regime.RANGING
    assert classify(40, 3.0, p) is Regime.VOLATILE
    assert classify(float("nan"), 1.0, p) is None
    assert risk_multiplier(Regime.RANGING, p) == 0.0
    assert risk_multiplier(Regime.TRENDING, p) == 1.0
    wild = AutoParams(transition_risk=5.0, volatile_risk=9.0)
    assert risk_multiplier(Regime.TRANSITION, wild) == 1.0  # can never exceed 1


def test_auto_mode_cannot_raise_risk_above_cap():
    rm = RiskManager(RiskConfig(risk_per_trade=0.005), 10_000)
    base = rm.size(SPEC, 10_000, 1.1, 1.095, 1.0)
    assert rm.size(SPEC, 10_000, 1.1, 1.095, 50.0) == base
    assert rm.size(SPEC, 10_000, 1.1, 1.095, 0.5) <= base / 2 + 1e-9
    assert rm.size(SPEC, 10_000, 1.1, 1.095, 0.0) == 0.0


def test_auto_skips_ranging_market_manual_does_not():
    df = ranging()
    # Disable the halts so both runs cover the same bars; otherwise the
    # worse-performing mode stops early and trade counts are not comparable.
    no_halt = RiskConfig(max_drawdown=0.95, daily_loss_limit=0.9)
    manual = run_backtest(df, TrendBreakout(P), no_halt, SPEC)
    auto = run_backtest(df, TrendBreakout(P, A), no_halt, SPEC)
    assert len(manual.trades) > 20
    assert len(auto.trades) < len(manual.trades) * 0.8
    assert auto.summary()["total_return"] > manual.summary()["total_return"]


def test_auto_trades_a_clear_trend_at_full_risk():
    df = trending()
    strat = TrendBreakout(P, A)
    prep = strat.prepare(df)
    sigs = [s for j in range(strat.warmup, len(df)) if (s := strat.signal_at(prep, j))]
    assert sigs, "auto mode should still trade a strong trend"
    assert all(s.side is Side.LONG for s in sigs)
    assert any(s.risk_multiplier == 1.0 and s.regime == "trending" for s in sigs)
    assert run_backtest(df, strat, RiskConfig(), SPEC).summary()["total_return"] > 0


def test_manual_mode_signals_unchanged_by_auto_code():
    df = random_walk(1500, seed=9)
    strat = TrendBreakout(P)
    prep = strat.prepare(df)
    assert "adx" not in prep.columns
    sigs = [strat.signal_at(prep, j) for j in range(len(df))]
    assert all(s.risk_multiplier == 1.0 for s in sigs if s)


def test_wizard_output_loads_for_every_choice(tmp_path):
    for mode in ("auto", "manual"):
        for level in RISK_LEVELS:
            path = tmp_path / f"{mode}_{level}.toml"
            path.write_text(render_config(Answers(mode=mode, risk_level=level,
                                                  symbols=("eurusd", " gbpjpy "))))
            st = load_settings(path)
            assert st.mode == mode
            assert st.bot.symbols == ["EURUSD", "GBPJPY"]
            assert st.risk.risk_per_trade == RISK_LEVELS[level][0]
            assert st.bot.dry_run is True and st.allow_live is False
            assert isinstance(st.build_strategy(), TrendBreakout)
            assert st.build_strategy().mode == mode


def test_wizard_rejects_bad_answers():
    with pytest.raises(ValueError):
        render_config(Answers(mode="turbo"))
    with pytest.raises(ValueError):
        render_config(Answers(symbols=()))


def test_example_config_is_valid_and_bad_settings_are_explained(tmp_path):
    st = load_settings("config.example.toml")
    assert st.mode == "auto" and st.bot.dry_run
    bad = tmp_path / "bad.toml"
    bad.write_text('[bot]\nmode = "auto"\n[risk]\nrisk_per_trade = 0.5\n')
    with pytest.raises(ConfigError, match="risk_per_trade"):
        load_settings(bad)
    typo = tmp_path / "typo.toml"
    typo.write_text('[risk]\nrisk_per_trad = 0.01\n')
    with pytest.raises(ConfigError, match="misspelled"):
        load_settings(typo)
