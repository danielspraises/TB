import asyncio
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from brokers.base import OpenTrade
from brokers.reconciler import Reconciler
from engine.backtest import BacktestConfig, run_backtest
from engine.risk_gate import PairSpec
from storage.db import ControlState, Database, next_utc_midnight
from tests.fakes import FakeBroker, synthetic_candles

NOW = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)
EURUSD = PairSpec("EUR_USD", 0.0001, 1.5, 5)


def run(coro):
    return asyncio.run(coro)


async def make_db():
    db = Database(":memory:")
    await db.connect()
    return db.for_user(1)


async def make_raw_db():
    db = Database(":memory:")
    await db.connect()
    return db


# ------------------------------------------------------------------ storage
def test_trade_lifecycle_and_pnl_window():
    async def go():
        db = await make_db()
        await db.insert_trade({"broker_trade_id": "1", "client_order_id": "c1", "instrument": "EUR_USD", "side": "LONG", "units": 1000, "entry_price": 1.1, "stop_loss": 1.09, "take_profit": 1.12, "opened_at": NOW, "thesis": "t", "invalidation": "i", "confidence": 0.8})
        assert [t["broker_trade_id"] for t in await db.open_trades()] == ["1"]
        await db.update_trade_stop("1", 1.095)
        assert (await db.get_trade("1"))["stop_loss"] == 1.095
        await db.close_trade_record("1", 1.11, 25.0, "TP", NOW)
        assert await db.open_trades() == []
        assert await db.realized_pnl_since(NOW - timedelta(hours=1)) == 25.0
        assert await db.realized_pnl_since(NOW + timedelta(hours=1)) == 0.0
        # duplicate client order id is ignored, not duplicated
        row = {"broker_trade_id": "2", "client_order_id": "c1", "instrument": "EUR_USD", "side": "LONG", "units": 1, "opened_at": NOW}
        await db.insert_trade(row)
        assert len(await db.recent_trades(10)) == 1

    run(go())


def test_audit_chat_candles_and_state():
    async def go():
        db = await make_raw_db()
        aid = await db.insert_audit(kind="proposal", instrument="EUR_USD", model="m", prompt_hash="h", inputs={"a": 1}, tool_calls=[], decision={"action": "HOLD"})
        await db.insert_verdict(aid, 1, {"approved": True}, True)
        (a,) = await db.recent_audits(1)
        assert a["prompt_hash"] == "h"
        await db.add_chat(5, "user", "hi")
        await db.add_chat(5, "assistant", "hello")
        await db.add_chat(6, "user", "other")
        assert [m["content"] for m in await db.recent_chat(5)] == ["hi", "hello"]
        n = await db.upsert_candles("EUR_USD", "H1", synthetic_candles(n=5, last_incomplete=True))
        assert n == 4  # incomplete candle not stored
        assert len(await db.get_candles("EUR_USD", "H1")) == 4
        await db.set_state("k", "v1")
        await db.set_state("k", "v2")
        assert await db.get_state("k") == "v2" and await db.get_state("nope", "d") == "d"

    run(go())


def test_control_state_pause_resume_kill_and_persistence(tmp_path):
    async def go():
        path = str(tmp_path / "t.db")
        db = Database(path)
        await db.connect()
        cs = ControlState(db)
        await cs.load()
        assert cs.label(NOW) == "ACTIVE"
        await cs.pause()
        assert cs.label(NOW) == "PAUSED"
        ok, _ = await cs.resume(NOW)
        assert ok and cs.label(NOW) == "ACTIVE"

        until = next_utc_midnight(NOW)
        await cs.auto_pause(until, "daily loss")
        ok, msg = await cs.resume(NOW)
        assert not ok and "daily loss" in msg and cs.is_paused(NOW)
        assert not cs.is_paused(until + timedelta(seconds=1))

        await cs.kill("weekly loss")
        ok, msg = await cs.resume(until + timedelta(days=1))
        assert not ok and cs.label(NOW) == "KILLED"
        await db.close()

        # survives a restart; only reset_kill clears it
        db2 = Database(path)
        await db2.connect()
        cs2 = ControlState(db2)
        await cs2.load()
        assert cs2.killed and cs2.kill_reason == "weekly loss"
        await cs2.reset_kill()
        cs3 = ControlState(db2)
        await cs3.load()
        assert not cs3.killed

    run(go())


def test_roll_periods_anchors_day_and_week():
    async def go():
        db = await make_raw_db()
        cs = ControlState(db)
        assert await cs.roll_periods(10_000.0, NOW) == (10_000.0, 10_000.0)
        assert await cs.roll_periods(9_900.0, NOW + timedelta(hours=3)) == (10_000.0, 10_000.0)  # same day/week: unchanged
        d, w = await cs.roll_periods(9_800.0, NOW + timedelta(days=1))  # Thursday: new day, same week
        assert (d, w) == (9_800.0, 10_000.0)
        d, w = await cs.roll_periods(9_700.0, NOW + timedelta(days=6))  # next ISO week
        assert (d, w) == (9_700.0, 9_700.0)

    run(go())


# ------------------------------------------------------------------ reconciler
def test_reconciler_adopts_syncs_closes_and_flags_naked():
    async def go():
        db = await make_db()
        broker = FakeBroker(NOW)
        # local knows trades 1 (stop differs) and 3 (already closed at broker)
        for tid, sl in (("1", 1.08), ("3", 1.07)):
            await db.insert_trade({"broker_trade_id": tid, "client_order_id": f"c{tid}", "instrument": "EUR_USD", "side": "LONG", "units": 1, "entry_price": 1.1, "stop_loss": sl, "opened_at": NOW})
        broker.trades = [
            OpenTrade("1", "EUR_USD", 1000, 1.1, 1.085, 1.12),  # stop moved at broker
            OpenTrade("2", "GBP_USD", -500, 1.3, None, None),  # unknown locally AND naked
        ]
        issues: list[str] = []

        async def on_issue(msg):
            issues.append(msg)

        rec = Reconciler(broker, db, on_issue=on_issue)
        rep = await rec.reconcile_once()
        assert rep.adopted == ["2"] and rep.closed_at_broker == ["3"] and rep.stop_synced == ["1"] and rep.naked == ["2"]
        assert (await db.get_trade("1"))["stop_loss"] == 1.085
        assert (await db.get_trade("3"))["status"] == "CLOSED"
        assert (await db.get_trade("2"))["source"] == "reconciler"
        assert issues and "NO STOP LOSS" in issues[0]
        assert broker.closed == []  # alert-only by default

        again = await rec.reconcile_once()  # idempotent: nothing new to adopt or close
        assert again.adopted == [] and again.closed_at_broker == []

    run(go())


def test_reconciler_can_close_naked_trades_when_enabled():
    async def go():
        db = await make_db()
        broker = FakeBroker(NOW)
        broker.trades = [OpenTrade("9", "EUR_USD", 1000, 1.1, None, None)]
        rep = await Reconciler(broker, db, close_naked=True).reconcile_once()
        assert rep.naked_closed == ["9"] and broker.closed == ["9"]

    run(go())


def test_reconciler_quiet_when_everything_matches():
    async def go():
        db = await make_db()
        broker = FakeBroker(NOW)
        broker.trades = [OpenTrade("1", "EUR_USD", 1000, 1.1, 1.09, 1.12)]
        await db.insert_trade({"broker_trade_id": "1", "client_order_id": "c", "instrument": "EUR_USD", "side": "LONG", "units": 1000, "entry_price": 1.1, "stop_loss": 1.09, "opened_at": NOW})
        called = []

        async def on_issue(m):
            called.append(m)

        rep = await Reconciler(broker, db, on_issue=on_issue).reconcile_once()
        assert not rep.has_issues and called == []

    run(go())


# ------------------------------------------------------------------ backtest mechanics
def flat_then(bars: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """300 flat bars (range 0.0020 -> ATR 0.0020) followed by hand-written bars (o,h,l,c)."""
    flat = [(1.1000, 1.1010, 1.0990, 1.1000)] * 300
    rows = flat + list(bars)
    times = pd.date_range("2024-01-01", periods=len(rows), freq="h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"]).assign(time=times, volume=1.0, complete=True)


def signal_at_299(df, i):
    return "LONG" if i == 299 else None


CFG = BacktestConfig(pair=EURUSD, spread_pips=1.0, slippage_pips=0.2, warmup_bars=250)


def test_backtest_take_profit_with_costs():
    r = run_backtest(flat_then([(1.1000, 1.1100, 1.0995, 1.1050)] + [(1.1050, 1.1060, 1.1040, 1.1050)] * 3), CFG, signal_at_299)
    (t,) = r.trades
    assert t["reason"] == "TP"
    assert t["entry"] == pytest.approx(1.1000 + 0.00005 + 0.00002)  # open + half spread + slippage
    assert t["exit"] == pytest.approx(t["entry"] + 0.006)  # 1.5 ATR stop * RR 2 = 0.006
    assert t["units"] == 16_666
    assert t["pnl"] == pytest.approx(16_666 * 0.006, rel=1e-6)
    assert r.stats["trades"] == 1 and r.stats["win_rate"] == 1.0


def test_backtest_same_bar_stop_and_target_resolves_to_stop():
    r = run_backtest(flat_then([(1.1000, 1.1100, 1.0900, 1.1000)] + [(1.1, 1.1, 1.1, 1.1)] * 2), CFG, signal_at_299)
    (t,) = r.trades
    assert t["reason"] == "SL" and t["pnl"] < 0
    # loses about the 0.5% risk budget (a little more because of slippage), never wildly more
    assert -60.0 < t["pnl"] < -49.0
    assert t["r_multiple"] < -0.99


def test_backtest_gap_through_stop_fills_at_open_not_stop():
    bars = [(1.1000, 1.1010, 1.0990, 1.1000), (1.0900, 1.0910, 1.0890, 1.0900), (1.09, 1.09, 1.09, 1.09)]
    r = run_backtest(flat_then(bars), CFG, signal_at_299)
    (t,) = r.trades
    assert t["reason"] == "SL_GAP" and t["exit"] < 1.0970  # far below the 1.0970 stop
    assert t["pnl"] < -100  # worse than the planned risk: gaps are not hidden


def test_backtest_short_side_mirrors_and_end_of_data_closes_position():
    def sig(df, i):
        return "SHORT" if i == 299 else None

    bars = [(1.1000, 1.1010, 1.0990, 1.1000)] * 3  # nothing triggers
    r = run_backtest(flat_then(bars), CFG, sig)
    (t,) = r.trades
    assert t["side"] == "SHORT" and t["reason"] == "END"
    assert t["entry"] == pytest.approx(1.1000 - 0.00005 - 0.00002)
    assert t["pnl"] < 0  # paid the spread, went nowhere


def test_backtest_default_strategy_runs_and_reports_sane_stats():
    candles = synthetic_candles(n=1500, drift=0.00002, vol=0.0006, last_incomplete=False)
    r = run_backtest(candles, BacktestConfig(pair=EURUSD))
    s = r.stats
    assert len(r.equity_curve) == 1500
    assert 0 <= s["max_drawdown_pct"] < 100 and 0 <= s["win_rate"] <= 1
    assert s["final_equity"] == pytest.approx(10_000 + sum(t["pnl"] for t in r.trades))
    for t in r.trades:  # risk per trade is bounded: stops can be beaten only by gaps/slippage
        assert t["pnl"] > -150
