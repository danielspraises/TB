from datetime import datetime, timezone

from tb.bot import Bot, BotConfig
from tb.broker import MockBroker
from tb.risk import RiskConfig, RiskManager
from tests.helpers import make_df, small_strategy


def breakout_candles():
    flat = [(1.1000, 1.1005, 1.0995, 1.1000 + (0.0002 if i % 2 else 0)) for i in range(60)]
    return make_df(flat + [(1.1000, 1.1030, 1.0999, 1.1028)])


def build(tmp_path, dry_run=False):
    broker = MockBroker({"EURUSD": breakout_candles()})
    risk = RiskManager(RiskConfig(), 10_000)
    cfg = BotConfig(symbols=["EURUSD"], dry_run=dry_run, state_path=str(tmp_path / "state.json"),
                    kill_file=str(tmp_path / "KILL"), pause_file=str(tmp_path / "PAUSE"))
    return broker, Bot(broker, small_strategy(), risk, cfg)


NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def test_opens_one_position_and_not_twice_on_same_bar(tmp_path):
    broker, bot = build(tmp_path)
    bot.step(NOW)
    bot.step(NOW)
    assert broker.orders_sent == 1
    pos = broker.positions()[0]
    assert pos.stop < pos.entry  # protective stop attached


def test_dry_run_sends_no_orders(tmp_path):
    broker, bot = build(tmp_path, dry_run=True)
    bot.step(NOW)
    assert broker.orders_sent == 0


def test_state_survives_restart_without_reentry(tmp_path):
    broker, bot = build(tmp_path)
    bot.step(NOW)
    # simulate a stop-out, then a restart on the same closed bar
    broker.close_position(broker.positions()[0])
    risk = RiskManager(RiskConfig(), 10_000)
    cfg = BotConfig(symbols=["EURUSD"], state_path=str(tmp_path / "state.json"),
                    kill_file=str(tmp_path / "KILL"), pause_file=str(tmp_path / "PAUSE"))
    bot2 = Bot(broker, small_strategy(), risk, cfg)
    bot2.step(NOW)
    assert broker.orders_sent == 1


def test_halted_bot_flattens_and_does_not_trade(tmp_path):
    broker, bot = build(tmp_path)
    bot.step(NOW)
    assert broker.positions()
    broker.equity = 8_000  # -20% from the 10k peak
    bot.step(NOW)
    assert bot.risk.halted
    assert not broker.positions()


def test_repeated_failures_stop_the_bot(tmp_path):
    broker, bot = build(tmp_path)
    broker.candles = {}  # every cycle will fail
    for _ in range(bot.cfg.max_consecutive_errors):
        bot.step(NOW)
    assert bot.stopped
