from datetime import datetime, timedelta, timezone

import pytest

from agent.schemas import TradeProposal
from brokers.base import OpenTrade, Quote
from engine.risk_gate import (
    AccountState,
    EconomicEvent,
    GateContext,
    PairSpec,
    RiskLimits,
    evaluate,
    evaluate_loss_locks,
    quote_to_account_rate,
    session_open,
    size_position,
    usd_direction,
)

# Wednesday 10:00 UTC: inside the 07-20 session
NOW = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)
EURUSD = PairSpec("EUR_USD", pip_size=0.0001, max_spread_pips=1.5, price_precision=5)
USDJPY = PairSpec("USD_JPY", pip_size=0.01, max_spread_pips=1.5, price_precision=3)


def proposal(action="OPEN_LONG", instrument="EUR_USD", conf=0.8, sl=1.5, rr=2.0):
    return TradeProposal(
        action=action,
        instrument=instrument,
        confidence=conf,
        stop_loss_atr_mult=sl,
        take_profit_rr=rr,
        thesis="H1 ADX 31 with EMA20 above EMA50.",
        invalidation="Close below 1.0800.",
    )


def ctx(**kw):
    base = dict(
        now=NOW,
        pair=EURUSD,
        account=AccountState(equity=10_000.0, day_start_equity=10_000.0, week_start_equity=10_000.0),
        quote=Quote("EUR_USD", bid=1.10000, ask=1.10010, time=NOW - timedelta(seconds=5)),
        atr=0.0010,
        open_trades=[],
        paused=False,
        killed=False,
        quote_to_account_rate=1.0,
        limits=RiskLimits(),
    )
    base.update(kw)
    return GateContext(**base)


def failed(v):
    return {c.name for c in v.checks if not c.passed}


# ------------------------------------------------------------------ happy path & sizing
def test_valid_long_is_approved_with_exact_sizing():
    v = evaluate(proposal(), ctx())
    assert v.approved, v.reasons
    # risk budget = 0.5% of 10k = 50. stop = 0.0010 * 1.5 = 15 pips, 0.0001/pip/unit => 0.0015/unit => 33,333 units
    assert v.units == 33_333
    assert v.stop_distance_pips == pytest.approx(15.0)
    assert v.risk_amount <= 50.0 + 1e-9
    assert v.risk_pct <= 0.5
    assert v.entry_reference_price == pytest.approx(1.10010)  # long enters at the ask
    assert v.stop_loss_price == pytest.approx(1.09860)
    assert v.take_profit_price == pytest.approx(1.10310)
    assert v.trigger is None


def test_short_prices_are_mirrored_and_enter_at_bid():
    v = evaluate(proposal("OPEN_SHORT"), ctx())
    assert v.approved, v.reasons
    assert v.entry_reference_price == pytest.approx(1.10000)
    assert v.stop_loss_price == pytest.approx(1.10150)
    assert v.take_profit_price == pytest.approx(1.09700)


def test_sizing_for_jpy_pair_uses_inverse_rate():
    q = Quote("USD_JPY", bid=150.00, ask=150.01, time=NOW)
    rate = quote_to_account_rate("USD_JPY", "USD", q.mid)
    v = evaluate(
        proposal(instrument="USD_JPY"),
        ctx(pair=USDJPY, quote=q, atr=0.20, quote_to_account_rate=rate),
    )
    assert v.approved, v.reasons
    # stop = 0.30 JPY = 30 pips. risk per unit = 0.30 JPY * (1/150.005) USD
    expected_units = int(50.0 / (0.30 / q.mid) + 1e-9)
    assert v.units == expected_units
    assert v.risk_pct <= 0.5


def test_size_position_never_exceeds_budget_for_many_inputs():
    for equity in (500.0, 1234.56, 10_000.0, 250_000.0):
        for atr in (0.0003, 0.0007, 0.0012, 0.0031):
            units, budget = size_position(equity, 0.5, atr * 1.5, 0.0001, 1.0)
            assert units * (atr * 1.5) <= budget + 1e-9


def test_oversized_risk_is_impossible_by_construction():
    # even a tiny account yields units that keep risk <= 0.5%
    v = evaluate(proposal(), ctx(account=AccountState(equity=1000.0, day_start_equity=1000.0, week_start_equity=1000.0)))
    assert v.approved and v.risk_pct <= 0.5


def test_account_too_small_for_one_unit_is_rejected():
    tiny = AccountState(equity=0.5, day_start_equity=0.5, week_start_equity=0.5)
    v = evaluate(proposal(), ctx(account=tiny, atr=1.0))  # 1.5 price units of stop, budget 0.0025
    assert not v.approved
    assert "size_at_least_one_unit" in failed(v)


def test_quote_to_account_rate_cases():
    assert quote_to_account_rate("EUR_USD", "USD", 1.1) == 1.0
    assert quote_to_account_rate("USD_JPY", "USD", 150.0) == pytest.approx(1 / 150.0)
    with pytest.raises(ValueError):
        quote_to_account_rate("EUR_GBP", "USD", 0.85)


# ------------------------------------------------------------------ rejections
def test_wide_spread_rejected():
    q = Quote("EUR_USD", bid=1.10000, ask=1.10030, time=NOW)  # 3 pips
    v = evaluate(proposal(), ctx(quote=q))
    assert not v.approved and "spread" in failed(v)


def test_spread_exactly_at_limit_is_allowed():
    q = Quote("EUR_USD", bid=1.10000, ask=1.10015, time=NOW)  # 1.5 pips
    assert evaluate(proposal(), ctx(quote=q)).approved


def test_stale_data_rejected():
    q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=NOW - timedelta(seconds=121))
    v = evaluate(proposal(), ctx(quote=q))
    assert not v.approved and "data_fresh" in failed(v)


def test_data_exactly_120s_old_is_accepted():
    q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=NOW - timedelta(seconds=120))
    assert evaluate(proposal(), ctx(quote=q)).approved


def test_future_dated_quote_rejected():
    q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=NOW + timedelta(minutes=10))
    assert "data_fresh" in failed(evaluate(proposal(), ctx(quote=q)))


def test_not_tradeable_rejected():
    q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=NOW, tradeable=False)
    assert "market_tradeable" in failed(evaluate(proposal(), ctx(quote=q)))


def test_low_confidence_rejected_and_boundary_accepted():
    assert "confidence" in failed(evaluate(proposal(conf=0.69), ctx()))
    assert evaluate(proposal(conf=0.70), ctx()).approved


def test_paused_and_killed_block_entries():
    assert "not_paused" in failed(evaluate(proposal(), ctx(paused=True)))
    assert "not_killed" in failed(evaluate(proposal(), ctx(killed=True)))


def test_hold_always_passes():
    v = evaluate(TradeProposal.hold("EUR_USD", "test"), ctx(killed=True, paused=True))
    assert v.approved and v.units == 0


def test_instrument_not_in_context_rejected():
    assert "instrument_allowed" in failed(evaluate(proposal(instrument="GBP_USD"), ctx()))


def test_outside_session_weekend_and_rollover_rejected():
    for when in (
        datetime(2025, 3, 5, 6, 59, tzinfo=timezone.utc),  # before open
        datetime(2025, 3, 5, 20, 0, tzinfo=timezone.utc),  # session end is exclusive
        datetime(2025, 3, 5, 22, 0, tzinfo=timezone.utc),  # rollover
        datetime(2025, 3, 8, 12, 0, tzinfo=timezone.utc),  # Saturday
    ):
        q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=when)
        v = evaluate(proposal(), ctx(now=when, quote=q))
        assert "session_open" in failed(v), when
    assert session_open(EURUSD, datetime(2025, 3, 5, 7, 0, tzinfo=timezone.utc))


def test_one_trade_per_pair_and_max_open_positions():
    existing = OpenTrade("1", "EUR_USD", 1000, 1.09, 1.08, 1.12)
    assert "one_trade_per_pair" in failed(evaluate(proposal(), ctx(open_trades=[existing])))

    three = [
        OpenTrade("1", "GBP_USD", 1000, 1.3, 1.29, 1.32),
        OpenTrade("2", "USD_JPY", -1000, 150.0, 151.0, 148.0),
        OpenTrade("3", "AUD_USD", 1000, 0.65, 0.64, 0.67),
    ]
    v = evaluate(proposal(), ctx(open_trades=three))
    assert "max_open_positions" in failed(v)


def test_usd_correlation_cap():
    # two trades already short USD (long GBP_USD, long AUD_USD): a long EUR_USD would be a third
    open_trades = [
        OpenTrade("1", "GBP_USD", 1000, 1.3, 1.29, 1.32),
        OpenTrade("2", "AUD_USD", 1000, 0.65, 0.64, 0.67),
    ]
    assert "usd_correlation" in failed(evaluate(proposal("OPEN_LONG"), ctx(open_trades=open_trades)))
    # opposite USD direction is fine
    assert "usd_correlation" not in failed(evaluate(proposal("OPEN_SHORT"), ctx(open_trades=open_trades)))
    assert usd_direction("USD_JPY", "LONG") == 1 and usd_direction("EUR_USD", "LONG") == -1


def test_news_blackout_high_impact_only_and_relevant_currency_only():
    soon = NOW + timedelta(minutes=10)
    high_usd = EconomicEvent("USD", "NFP", "high", soon)
    assert "news_blackout" in failed(evaluate(proposal(), ctx(events=[high_usd])))
    assert evaluate(proposal(), ctx(events=[EconomicEvent("USD", "x", "medium", soon)])).approved
    assert evaluate(proposal(), ctx(events=[EconomicEvent("JPY", "x", "high", soon)])).approved
    assert evaluate(proposal(), ctx(events=[EconomicEvent("USD", "x", "high", NOW + timedelta(hours=3))])).approved
    just_after = EconomicEvent("EUR", "ECB", "high", NOW - timedelta(minutes=10))
    assert "news_blackout" in failed(evaluate(proposal(), ctx(events=[just_after])))


def test_stop_and_rr_must_be_within_limits():
    assert "stop_mult_in_range" in failed(evaluate(proposal(sl=0.1), ctx()))
    assert "stop_mult_in_range" in failed(evaluate(proposal(sl=9.0), ctx()))
    assert "rr_in_range" in failed(evaluate(proposal(rr=0.5), ctx()))


# ------------------------------------------------------------------ drawdown locks
def test_daily_loss_breach_blocks_and_requests_pause():
    acct = AccountState(equity=9_800.0, day_start_equity=10_000.0, week_start_equity=10_000.0)  # exactly -2.0%
    v = evaluate(proposal(), ctx(account=acct))
    assert not v.approved and "daily_loss" in failed(v)
    assert v.trigger == "PAUSE_DAY"


def test_daily_loss_just_under_limit_passes():
    acct = AccountState(equity=9_801.0, day_start_equity=10_000.0, week_start_equity=10_000.0)
    v = evaluate(proposal(), ctx(account=acct))
    assert v.approved and v.trigger is None


def test_weekly_loss_breach_requests_kill_even_if_daily_also_breached():
    acct = AccountState(equity=9_400.0, day_start_equity=9_900.0, week_start_equity=10_000.0)  # -6% week, -5% day
    v = evaluate(proposal(), ctx(account=acct))
    assert not v.approved and v.trigger == "KILL"


def test_unrealized_losses_count_because_equity_is_nav():
    acct = AccountState(equity=9_790.0, day_start_equity=10_000.0, week_start_equity=10_000.0)
    assert evaluate_loss_locks(acct, RiskLimits()).trigger == "PAUSE_DAY"


def test_loss_locks_fire_without_any_proposal():
    limits = RiskLimits()
    ok = AccountState(equity=9_950.0, day_start_equity=10_000.0, week_start_equity=10_000.0)
    assert evaluate_loss_locks(ok, limits) is None
    weekly = AccountState(equity=9_500.0, day_start_equity=9_600.0, week_start_equity=10_000.0)
    assert evaluate_loss_locks(weekly, limits).trigger == "KILL"
    gain = AccountState(equity=11_000.0, day_start_equity=10_000.0, week_start_equity=10_000.0)
    assert evaluate_loss_locks(gain, limits) is None


# ------------------------------------------------------------------ ADJUST_STOP / CLOSE
def long_trade(sl=1.0950):
    return OpenTrade("7", "EUR_USD", 5000, 1.1000, sl, 1.12)


def test_adjust_stop_can_tighten_long():
    v = evaluate(proposal("ADJUST_STOP", sl=1.0), ctx(open_trades=[long_trade()]))  # bid 1.1000 - 0.0010
    assert v.approved, v.reasons
    assert v.new_stop_price == pytest.approx(1.0990)
    assert v.trade_id == "7"


def test_adjust_stop_cannot_loosen_long():
    v = evaluate(proposal("ADJUST_STOP", sl=4.0), ctx(open_trades=[long_trade(sl=1.0990)]))  # would be 1.0960
    assert not v.approved and "tightens_only" in failed(v)


def test_adjust_stop_short_direction():
    short = OpenTrade("8", "EUR_USD", -5000, 1.1000, 1.1050, 1.09)
    ok = evaluate(proposal("ADJUST_STOP", sl=1.0), ctx(open_trades=[short]))  # ask 1.1001 + 0.0010
    assert ok.approved and ok.new_stop_price == pytest.approx(1.1011)
    wider = OpenTrade("9", "EUR_USD", -5000, 1.1000, 1.1005, 1.09)
    assert not evaluate(proposal("ADJUST_STOP", sl=2.0), ctx(open_trades=[wider])).approved


def test_adjust_stop_needs_position_and_fresh_data():
    assert "position_exists" in failed(evaluate(proposal("ADJUST_STOP"), ctx()))
    q = Quote("EUR_USD", bid=1.1, ask=1.1001, time=NOW - timedelta(minutes=10))
    assert "data_fresh" in failed(evaluate(proposal("ADJUST_STOP"), ctx(open_trades=[long_trade()], quote=q)))


def test_close_allowed_when_paused_or_killed_but_needs_position():
    v = evaluate(proposal("CLOSE"), ctx(open_trades=[long_trade()], paused=True, killed=True))
    assert v.approved and v.trade_id == "7"
    assert not evaluate(proposal("CLOSE"), ctx()).approved
