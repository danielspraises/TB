import json
from datetime import datetime, timedelta, timezone

import tb.bot as botmod
from tb.bot import Bot, BotConfig
from tb.broker import MockBroker
from tb.models import Side
from tb.risk import RiskConfig, RiskManager
from tb.status import StatusWriter, read_equity, read_events, read_status
from tests.helpers import make_df, small_strategy
from tests.test_bot import breakout_candles

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def build(tmp_path, dry_run=False, candles=None, **cfg_kw):
    broker = MockBroker({"EURUSD": candles if candles is not None else breakout_candles()})
    writer = StatusWriter(tmp_path / "rt", equity_every=0)
    cfg = BotConfig(symbols=["EURUSD"], dry_run=dry_run, state_path=str(tmp_path / "state.json"),
                    kill_file=str(tmp_path / "KILL"), pause_file=str(tmp_path / "PAUSE"),
                    poll_seconds=30, **cfg_kw)
    bot = Bot(broker, small_strategy(), RiskManager(RiskConfig(), 10_000), cfg,
              status=writer, config_hash="abc123")
    return broker, bot, tmp_path / "rt"


def test_never_started_and_unreadable(tmp_path):
    assert read_status(tmp_path / "nothing")["state"] == "never_started"
    (tmp_path / "status.json").write_text("{not json")
    assert read_status(tmp_path)["state"] == "unreadable"


def test_running_then_stale_when_heartbeat_stops(tmp_path):
    _, bot, rt = build(tmp_path)
    bot.step(NOW)
    s = read_status(rt, now=NOW + timedelta(seconds=10))
    assert s["state"] == "running" and s["heartbeat_age"] == 10
    assert s["mode"] == "manual" and s["config_hash"] == "abc123"
    assert s["account"]["equity"] == 10_000 and s["account"]["is_demo"] is True
    # the bot window was closed: nothing updates, so time passing makes it stale
    later = read_status(rt, now=NOW + timedelta(minutes=10))
    assert later["state"] == "stale" and later["heartbeat_age"] == 600


def test_status_lists_positions_symbols_and_risk(tmp_path):
    broker, bot, rt = build(tmp_path)
    bot.step(NOW)
    s = read_status(rt, now=NOW)
    assert len(s["positions"]) == 1 and s["positions"][0]["side"] == "long"
    assert s["symbols"]["EURUSD"]["last_bar"]
    assert s["risk"]["halted"] is False and s["risk"]["max_drawdown_limit"] == 0.10
    assert s["risk"]["drawdown"] == 0.0


def test_events_are_plain_language_and_newest_first(tmp_path):
    _, bot, rt = build(tmp_path)
    bot.step(NOW)
    events = read_events(rt)
    assert events[0]["kind"] == "open"
    assert "Opened a buy" in events[0]["msg"] and "EURUSD" in events[0]["msg"]
    assert all({"ts", "kind", "level", "msg"} <= set(e) for e in events)


def test_dry_run_event_says_no_order_sent(tmp_path):
    broker, bot, rt = build(tmp_path, dry_run=True)
    bot.step(NOW)
    assert broker.orders_sent == 0
    ev = read_events(rt)[0]
    assert ev["kind"] == "practice" and "No order was sent" in ev["msg"]
    assert read_status(rt, now=NOW)["dry_run"] is True


def test_no_signal_bar_reports_a_check(tmp_path):
    flat = make_df([(1.1, 1.1005, 1.0995, 1.1)] * 60)
    _, bot, rt = build(tmp_path, candles=flat)
    bot.step(NOW)
    assert read_events(rt)[0]["kind"] == "check"
    bot.step(NOW + timedelta(seconds=30))  # same bar: nothing new to report
    assert len(read_events(rt)) == 1


def test_pause_blocks_new_trades_but_is_reported_once(tmp_path):
    broker, bot, rt = build(tmp_path)
    (tmp_path / "PAUSE").write_text("")
    bot.step(NOW)
    bot.step(NOW + timedelta(seconds=30))
    assert broker.orders_sent == 0
    kinds = [e["kind"] for e in read_events(rt)]
    assert kinds.count("pause") == 1 and "skip" in kinds
    assert read_status(rt, now=NOW)["state"] == "paused"
    (tmp_path / "PAUSE").unlink()
    bot.last_bar.clear()  # pretend a new bar arrived
    bot.step(NOW + timedelta(seconds=60))
    assert broker.orders_sent == 1
    assert read_status(rt, now=NOW + timedelta(seconds=60))["state"] == "running"
    assert "resume" in [e["kind"] for e in read_events(rt)]


def test_pause_still_manages_open_trades(tmp_path):
    broker, bot, rt = build(tmp_path)
    bot.step(NOW)  # opens a trade
    pos = broker.positions()[0]
    (tmp_path / "PAUSE").write_text("")
    # a steady climb (calm ranges) should ratchet the trailing stop even while paused
    rows = [(1.1, 1.1005, 1.0995, 1.1 + (0.0002 if i % 2 else 0)) for i in range(60)]
    rows += [(1.1000, 1.1030, 1.0999, 1.1028)]
    price = 1.1028
    for _ in range(12):
        rows.append((price, price + 0.0017, price - 0.0001, price + 0.0015))
        price += 0.0015
    broker.candles["EURUSD"] = make_df(rows)
    old_stop = pos.stop
    bot.step(NOW + timedelta(seconds=30))
    assert broker.positions()[0].stop > old_stop
    assert broker.orders_sent == 1


def test_risk_block_is_explained(tmp_path):
    broker, bot, rt = build(tmp_path)
    bot.risk.cfg.max_positions = 0
    bot.step(NOW)
    ev = read_events(rt)[0]
    assert ev["kind"] == "skip" and "risk rule" in ev["msg"]


def test_halt_is_reported_and_status_shows_it(tmp_path):
    broker, bot, rt = build(tmp_path)
    bot.step(NOW)
    broker.equity = 8_000
    bot.step(NOW + timedelta(seconds=30))
    s = read_status(rt, now=NOW + timedelta(seconds=30))
    assert s["risk"]["halted"] and s["risk"]["drawdown"] > 0.1
    msgs = " ".join(e["msg"] for e in read_events(rt))
    assert "Trading halted" in msgs and "closed because trading is halted" in msgs
    assert s["positions"] == []


def test_position_closed_by_stop_is_noticed(tmp_path):
    broker, bot, rt = build(tmp_path)
    bot.step(NOW)
    broker.close_position(broker.positions()[0])  # the broker's stop-loss fired
    bot.last_bar.clear()
    bot.step(NOW + timedelta(seconds=30))
    assert "closed" in [e["kind"] for e in read_events(rt)]


def test_errors_are_visible_and_repeated_failure_marks_stopped(tmp_path):
    broker, bot, rt = build(tmp_path)
    broker.candles = {}
    bot.step(NOW)
    s = read_status(rt, now=NOW)
    assert s["state"] == "running" and s["errors"] == 1 and "no data" in s["last_error"]
    for i in range(4):
        bot.step(NOW + timedelta(seconds=30 * (i + 1)))
    s = read_status(rt, now=NOW + timedelta(seconds=150))
    assert s["state"] == "stopped" and "failed checks" in s["stop_reason"]


def guarded_sleep(bot, monkeypatch, on_sleep=None, limit=5):
    """Replace time.sleep so a bug can never hang the test suite."""
    calls = {"n": 0}

    def fake(_seconds):
        calls["n"] += 1
        assert calls["n"] <= limit, "bot loop did not stop"
        if on_sleep:
            on_sleep(calls["n"])

    monkeypatch.setattr(botmod.time, "sleep", fake)


def test_kill_file_flattens_stops_and_is_consumed(tmp_path, monkeypatch):
    broker, bot, rt = build(tmp_path)
    bot.step(NOW)
    assert broker.positions()
    # the dashboard (or you) creates KILL while the bot is running
    guarded_sleep(bot, monkeypatch, on_sleep=lambda n: (tmp_path / "KILL").write_text(""))
    bot.run_forever()
    assert not broker.positions()
    assert not (tmp_path / "KILL").exists()  # consumed, so a restart is not killed again
    s = read_status(rt)
    assert s["state"] == "stopped" and "closed 1 position" in s["stop_reason"]
    kinds = [e["kind"] for e in read_events(rt)]
    assert kinds[0] == "stop" and "kill" in kinds


def test_stale_kill_file_does_not_kill_a_fresh_start(tmp_path, monkeypatch):
    broker, bot, rt = build(tmp_path, dry_run=True)
    (tmp_path / "KILL").write_text("")  # left over, e.g. clicked while the bot was off
    guarded_sleep(bot, monkeypatch, on_sleep=lambda n: setattr(bot, "stopped", True))
    bot.run_forever()
    msgs = " ".join(e["msg"] for e in read_events(rt))
    assert "Ignored an old stop request" in msgs
    assert "Emergency stop" not in msgs  # it ran a cycle instead of being killed


def test_equity_history_is_throttled_and_events_rotate(tmp_path):
    w = StatusWriter(tmp_path, max_bytes=300, equity_every=300)
    for i in range(10):
        w.equity(NOW + timedelta(seconds=i * 100), 10_000 + i)
    assert len(read_equity(tmp_path)) == 4  # one point per 300 s
    for i in range(20):
        w.event("check", f"message number {i}", now=NOW)
    assert (tmp_path / "events.jsonl.old").exists()
    assert read_events(tmp_path, limit=5)[0]["msg"] == "message number 19"


def test_half_written_event_line_is_ignored(tmp_path):
    w = StatusWriter(tmp_path)
    w.event("check", "good", now=NOW)
    with (tmp_path / "events.jsonl").open("a") as f:
        f.write('{"ts": "2026-12-13T12:00:00Z", "kind": "che')
    assert [e["msg"] for e in read_events(tmp_path)] == ["good"]


# ---- startup / crash diagnostics -------------------------------------------

from tb.status import (clear_startup_failure, explain_startup_error,  # noqa: E402
                       record_startup_failure)


def test_hints_are_specific_for_the_common_first_run_problems():
    cases = {
        "MT5 initialize failed: (-10005, 'IPC timeout')": "Open the MetaTrader 5 app",
        "MetaTrader5 package not installed (Windows only)": "setup.bat",
        "MT5 has no logged-in account": "not logged in",
        "Real-money account detected and allow_live is false. Aborting.": "demo account",
        "unknown symbol EURUSD.x": "Ctrl+M",
        "Settings problem: risk_per_trade must be between 0 and 0.02": "Settings page",
        "config.toml not found. Run setup.bat first.": "setup.bat",
        "ModuleNotFoundError: No module named 'pandas'": "setup.bat",
    }
    for message, expect in cases.items():
        assert expect in explain_startup_error(message), message
    assert "bot.log" in explain_startup_error("something nobody anticipated")


def test_failure_shows_until_a_newer_heartbeat_replaces_it(tmp_path):
    record_startup_failure(tmp_path, "MT5 initialize failed: nope", now=NOW)
    s = read_status(tmp_path, now=NOW + timedelta(seconds=5))
    assert s["state"] == "failed" and s["failure"]["phase"] == "starting"
    assert "MetaTrader 5" in s["failure"]["hint"]

    # a later successful start writes a newer heartbeat: the failure no longer applies
    _, bot, rt = build(tmp_path)
    bot.step(NOW + timedelta(minutes=1))
    assert read_status(rt, now=NOW + timedelta(minutes=1, seconds=5))["state"] == "running"
    clear_startup_failure(rt)
    assert not (rt / "startup_error.json").exists()


def test_crash_after_running_is_reported_as_a_failure(tmp_path):
    _, bot, rt = build(tmp_path)
    bot.step(NOW)
    record_startup_failure(rt, "ValueError: boom", phase="running", now=NOW + timedelta(seconds=40))
    s = read_status(rt, now=NOW + timedelta(seconds=45))
    assert s["state"] == "failed" and s["failure"]["phase"] == "running"


def test_garbage_failure_file_does_not_break_status(tmp_path):
    (tmp_path / "startup_error.json").write_text("{nope")
    assert read_status(tmp_path)["state"] == "never_started"
    (tmp_path / "startup_error.json").write_text('{"ts": "not a date"}')
    assert read_status(tmp_path)["state"] == "failed"


def test_real_run_bot_script_explains_itself_when_mt5_is_unavailable(tmp_path):
    """Runs the actual script. Linux has no MetaTrader 5, which is the same failure a
    Windows PC shows when MT5 is missing, so the message and dashboard state are real."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    from tb.wizard import Answers, render_config

    (tmp_path / "config.toml").write_text(render_config(Answers()))
    root = Path(__file__).resolve().parents[1]
    run = subprocess.run([sys.executable, str(root / "scripts" / "run_bot.py")], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": str(root)})
    assert run.returncode == 1
    assert "THE BOT DID NOT START" in run.stdout and "What to do" in run.stdout
    state = read_status(tmp_path / "runtime")
    assert state["state"] == "failed"
    assert "MetaTrader5" in state["failure"]["message"]
    assert (tmp_path / "logs" / "bot.log").exists()


def test_run_bot_without_config_points_at_setup(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    run = subprocess.run([sys.executable, str(root / "scripts" / "run_bot.py")], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": str(root)})
    assert run.returncode == 1 and "setup.bat" in run.stdout
    assert read_status(tmp_path / "runtime")["state"] == "failed"
