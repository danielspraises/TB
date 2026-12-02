from datetime import datetime

from tb.models import Position, Side, fx_spec
from tb.risk import RiskConfig, RiskManager, loss_at_stop

EUR = fx_spec("EURUSD")
SPECS = {s: fx_spec(s) for s in ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD")}
T0 = datetime(2026, 1, 5, 8, 0)


def test_size_risks_half_percent_and_floors_to_step():
    rm = RiskManager(RiskConfig(risk_per_trade=0.005), 10_000)
    # 50-pip stop, $1 per tick per lot -> $500 per lot; budget $50 -> 0.10 lot
    vol = rm.size(EUR, 10_000, 1.1000, 1.0950)
    assert vol == 0.10
    assert loss_at_stop(EUR, vol, 1.1000, 1.0950) <= 50 + 1e-9


def test_size_never_rounds_up_past_budget():
    rm = RiskManager(RiskConfig(risk_per_trade=0.005), 10_000)
    vol = rm.size(EUR, 10_000, 1.1000, 1.0930)  # $700/lot -> 0.0714 -> 0.07
    assert vol == 0.07
    assert loss_at_stop(EUR, vol, 1.1, 1.093) <= 50


def test_size_returns_zero_when_below_min_lot():
    rm = RiskManager(RiskConfig(risk_per_trade=0.005), 500)
    assert rm.size(EUR, 500, 1.1000, 1.0900) == 0.0  # budget $2.5, $1000/lot


def test_drawdown_halt_is_sticky_and_survives_restart():
    rm = RiskManager(RiskConfig(max_drawdown=0.10), 10_000)
    rm.update(10_000, T0)
    rm.update(8_900, datetime(2026, 1, 6))
    assert rm.halted
    rm.update(10_500, datetime(2026, 1, 7))  # recovery does not un-halt
    assert rm.halted

    fresh = RiskManager(RiskConfig(max_drawdown=0.10), 10_000)
    fresh.load_dict(rm.to_dict())
    assert fresh.halted
    ok, _ = fresh.can_open(EUR, Side.LONG, 0.1, 1.1, 1.095, 10_000, [], SPECS)
    assert not ok


def test_daily_loss_blocks_today_then_resets_tomorrow():
    rm = RiskManager(RiskConfig(daily_loss_limit=0.02), 10_000)
    rm.update(10_000, T0)
    rm.update(9_790, datetime(2026, 1, 5, 14, 0))
    assert rm.day_halted
    ok, reason = rm.can_open(EUR, Side.LONG, 0.1, 1.1, 1.095, 9_790, [], SPECS)
    assert not ok and "daily" in reason
    rm.update(9_790, datetime(2026, 1, 6, 0, 5))
    assert not rm.day_halted


def test_open_risk_cap():
    rm = RiskManager(RiskConfig(max_open_risk=0.01, max_positions=5), 10_000)
    open_pos = [Position(1, "GBPUSD", Side.LONG, 0.15, 1.25, 1.2467)]  # ~$49.5 risk
    # new trade risking $60 -> total ~$110 > $100 cap
    ok, reason = rm.can_open(EUR, Side.LONG, 0.12, 1.1, 1.095, 10_000, open_pos, SPECS)
    assert not ok and "open risk" in reason


def test_max_positions_and_duplicate_symbol():
    rm = RiskManager(RiskConfig(max_positions=1), 10_000)
    open_pos = [Position(1, "GBPUSD", Side.LONG, 0.01, 1.25, 1.24)]
    ok, reason = rm.can_open(EUR, Side.LONG, 0.01, 1.1, 1.09, 10_000, open_pos, SPECS)
    assert not ok and "max positions" in reason

    rm2 = RiskManager(RiskConfig(max_positions=5), 10_000)
    dup = [Position(1, "EURUSD", Side.LONG, 0.01, 1.1, 1.09)]
    ok, reason = rm2.can_open(EUR, Side.LONG, 0.01, 1.1, 1.09, 10_000, dup, SPECS)
    assert not ok and "already open" in reason


def test_currency_exposure_blocks_stacked_usd_bet():
    rm = RiskManager(RiskConfig(max_currency_exposure=2, max_open_risk=0.5, max_positions=9), 10_000)
    # long EURUSD and long GBPUSD are both short USD (-2); a long AUDUSD makes -3
    open_pos = [
        Position(1, "EURUSD", Side.LONG, 0.01, 1.1, 1.09),
        Position(2, "GBPUSD", Side.LONG, 0.01, 1.25, 1.24),
    ]
    aud = SPECS["AUDUSD"]
    ok, reason = rm.can_open(aud, Side.LONG, 0.01, 0.66, 0.65, 10_000, open_pos, SPECS)
    assert not ok and "USD" in reason
    # a short AUDUSD is long USD and is allowed
    ok, _ = rm.can_open(aud, Side.SHORT, 0.01, 0.66, 0.67, 10_000, open_pos, SPECS)
    assert ok
