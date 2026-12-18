"""Entrypoint: scheduler + Telegram bot + reconciliation loop, with graceful shutdown.

    python main.py                 run the agent (practice mode unless OANDA_ENV=live AND armed)
    python main.py --reset-kill    clear a latched kill-switch (manual action) and exit

`Runtime` holds the trading pipeline and is independent of Telegram / APScheduler so it can be tested.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from datetime import datetime, timezone
from typing import Awaitable, Callable

from agent.claude_client import ClaudeClient, ProposalResult, plain_alert
from agent.schemas import RiskVerdict, TradeProposal
from agent.tools import EconomicCalendar, StubCalendar, ToolExecutor
from brokers.base import BrokerInterface, deterministic_client_id
from brokers.reconciler import Reconciler
from engine.market_context import build_snapshot
from engine.risk_gate import (
    AccountState,
    GateContext,
    PairSpec,
    RiskLimits,
    evaluate,
    evaluate_loss_locks,
    quote_to_account_rate,
)
from storage.db import ControlState, Database, next_utc_midnight

log = logging.getLogger("fx-agent")

Notifier = Callable[[str], Awaitable[None]]


async def _noop_notify(_: str) -> None:
    return None


class Runtime:
    """The trading pipeline: snapshot -> Claude proposal -> HARD RISK GATE -> broker."""

    def __init__(
        self,
        broker: BrokerInterface,
        db: Database,
        claude: ClaudeClient,
        control: ControlState,
        pairs: dict[str, PairSpec],
        limits: RiskLimits,
        calendar: EconomicCalendar | None = None,
        notify: Notifier = _noop_notify,
        account_currency: str = "USD",
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        reconcile_seconds: int = 60,
    ) -> None:
        self.reconcile_seconds = reconcile_seconds
        self.broker, self.db, self.claude, self.control = broker, db, claude, control
        self.pairs, self.limits = pairs, limits
        self.calendar = calendar or StubCalendar()
        self.notify = notify
        self.account_currency = account_currency
        self.clock = clock
        self.executor = ToolExecutor(broker, db, pairs, self.calendar, control)
        self._lock = asyncio.Lock()  # serialises anything that can open/close/modify trades

    # ------------------------------------------------------------------ locks (non-LLM)
    async def check_locks(self) -> str | None:
        """Evaluate daily/weekly loss limits against live equity. Runs on a timer, independent of Claude."""
        now = self.clock()
        acct = await self.broker.get_account_summary()
        day, week = await self.control.roll_periods(acct.equity, now)
        await self._publish_account(acct, day, week, now)  # read-only dashboard feed; never raises
        if self.control.killed:
            return None
        lock = evaluate_loss_locks(AccountState(acct.equity, day, week, acct.currency), self.limits)
        if lock is None:
            return None
        await self.apply_trigger(lock.trigger, lock.detail)
        return lock.trigger

    async def _publish_account(self, acct, day: float, week: float, now: datetime) -> None:
        """Write a snapshot the read-only dashboard can render. Failures are logged, never raised."""
        try:
            trades = await self.broker.get_open_trades()
            snap = {
                "ts": now.isoformat(),
                "balance": acct.balance,
                "equity": acct.equity,
                "unrealized_pnl": acct.unrealized_pnl,
                "currency": acct.currency,
                "day_start_equity": day,
                "week_start_equity": week,
                "open_trades": [
                    {"trade_id": t.trade_id, "instrument": t.instrument, "side": t.side, "units": abs(t.units), "entry": t.entry_price, "stop_loss": t.stop_loss, "take_profit": t.take_profit, "unrealized_pnl": t.unrealized_pnl, "opened_at": t.open_time.isoformat() if t.open_time else None}
                    for t in trades
                ],
            }
            await self.db.set_state("account", json.dumps(snap))
            last = getattr(self, "_last_equity_log", None)
            if last is None or (now - last).total_seconds() >= 300:  # one point per 5 minutes
                await self.db.log_equity(now, acct.equity, acct.balance)
                self._last_equity_log = now
        except Exception:  # noqa: BLE001
            log.exception("could not publish account snapshot")

    async def apply_trigger(self, trigger: str, detail: str) -> None:
        now = self.clock()
        if trigger == "KILL":
            if not self.control.killed:
                await self.kill(f"weekly loss limit: {detail}")
        elif trigger == "PAUSE_DAY":
            already = self.control.auto_pause_until is not None and now < self.control.auto_pause_until
            if not already:
                until = next_utc_midnight(now)
                await self.control.auto_pause(until, detail)
                await self.notify(f"AUTO-PAUSE: {detail}. No new trades until {until:%Y-%m-%d %H:%M} UTC. Open trades keep their SL/TP.")

    # ------------------------------------------------------------------ analysis cycle
    async def run_cycle(self) -> None:
        """One scheduled pass over every configured pair (called on candle close)."""
        for instrument in self.pairs:
            try:
                await self.analyze_pair(instrument)
            except Exception:  # noqa: BLE001 - one pair failing must not stop the others
                log.exception("analysis of %s failed", instrument)
        try:
            await self.db.set_state("last_cycle_at", self.clock().isoformat())
        except Exception:  # noqa: BLE001
            log.exception("could not record last cycle time")

    async def analyze_pair(self, instrument: str) -> RiskVerdict | None:
        if self.control.killed:
            log.info("killed: skipping %s", instrument)
            return None
        pair = self.pairs[instrument]
        async with self._lock:
            await self.check_locks()  # lock state must be current before anything else
            if self.control.killed:
                return None
            now = self.clock()
            snapshot = await build_snapshot(self.broker, pair, now)
            result = await self.claude.propose_trade(snapshot, self.executor)
            proposal = result.proposal
            audit_id = await self._record_audit(result)

            if proposal.action == "HOLD":
                log.info("%s HOLD (%s)", instrument, proposal.thesis)
                return None

            verdict = await self._gate(proposal, pair)
            await self.db.set_audit_verdict(audit_id, verdict.model_dump(mode="json"))
            if verdict.trigger:
                await self.apply_trigger(verdict.trigger, "; ".join(verdict.reasons) or verdict.trigger)
            if not verdict.approved:
                log.info("%s %s REJECTED by risk gate: %s", instrument, proposal.action, verdict.reasons)
                return verdict

            primary = snapshot.timeframes["H1"]
            await self._execute(proposal, verdict, pair, primary.candle_time.isoformat(), audit_id)
            return verdict

    async def _record_audit(self, result: ProposalResult) -> int:
        a = result.audit
        return await self.db.insert_audit(
            kind=a.get("kind", "proposal"),
            instrument=a.get("instrument"),
            model=a.get("model"),
            prompt_hash=a.get("prompt_hash"),
            inputs=a.get("inputs"),
            tool_calls=a.get("tool_calls"),
            decision=a.get("decision"),
            error=a.get("error"),
        )

    async def _gate(self, proposal: TradeProposal, pair: PairSpec) -> RiskVerdict:
        """Build a FRESH gate context (quote, account, positions) right before deciding."""
        now = self.clock()
        quote = (await self.broker.get_pricing([pair.instrument]))[pair.instrument]
        acct = await self.broker.get_account_summary()
        day, week = await self.control.roll_periods(acct.equity, now)
        open_trades = await self.broker.get_open_trades()
        events = await self.calendar.upcoming([pair.base, pair.quote], 1, now)

        # ATR comes from the engine (primary timeframe), never from Claude
        from engine.market_context import build_timeframe_features

        feats = await build_timeframe_features(self.broker, pair, "H1", quote.spread_pips(pair.pip_size))
        try:
            rate = quote_to_account_rate(pair.instrument, acct.currency, quote.mid)
        except ValueError as exc:
            return RiskVerdict(approved=False, action=proposal.action, instrument=proposal.instrument, reasons=[f"currency conversion: {exc}"])
        ctx = GateContext(
            now=now,
            pair=pair,
            account=AccountState(acct.equity, day, week, acct.currency),
            quote=quote,
            atr=feats.atr_14 or 0.0,
            open_trades=open_trades,
            paused=self.control.is_paused(now),
            killed=self.control.killed,
            quote_to_account_rate=rate,
            limits=self.limits,
            events=events,
        )
        return evaluate(proposal, ctx)

    async def _execute(self, p: TradeProposal, v: RiskVerdict, pair: PairSpec, signal_time: str, audit_id: int) -> None:
        if p.action in ("OPEN_LONG", "OPEN_SHORT"):
            assert v.stop_loss_price and v.take_profit_price and v.units >= 1  # gate guarantees this
            units = v.units if v.side == "LONG" else -v.units
            cid = deterministic_client_id(pair.instrument, v.side or "", signal_time, p.fingerprint())
            res = await self.broker.place_market_order_with_sl_tp(pair.instrument, units, v.stop_loss_price, v.take_profit_price, cid)
            await self.db.insert_trade(
                {
                    "broker_trade_id": res.trade_id,
                    "client_order_id": cid,
                    "instrument": pair.instrument,
                    "side": v.side,
                    "units": abs(res.units),
                    "entry_price": res.fill_price,
                    "stop_loss": v.stop_loss_price,
                    "take_profit": v.take_profit_price,
                    "opened_at": self.clock(),
                    "thesis": p.thesis,
                    "invalidation": p.invalidation,
                    "confidence": p.confidence,
                    "audit_id": audit_id,
                    "source": "agent",
                }
            )
            data = {"side": v.side, "instrument": pair.instrument, "units": abs(res.units), "entry": res.fill_price, "stop_loss": v.stop_loss_price, "take_profit": v.take_profit_price, "risk_pct": round(v.risk_pct or 0, 3), "confidence": p.confidence, "thesis": p.thesis}
            await self.notify(await self.claude.format_alert("TRADE_OPENED", data))
        elif p.action == "ADJUST_STOP":
            await self.broker.modify_trade_sl(v.trade_id, v.new_stop_price)
            await self.db.update_trade_stop(v.trade_id, v.new_stop_price)
            await self.notify(await self.claude.format_alert("STOP_ADJUSTED", {"instrument": pair.instrument, "trade_id": v.trade_id, "new_stop": v.new_stop_price}))
        elif p.action == "CLOSE":
            res = await self.broker.close_trade(v.trade_id)
            await self.db.close_trade_record(v.trade_id, res.close_price, res.realized_pnl, "agent_close")
            await self.notify(await self.claude.format_alert("TRADE_CLOSED", {"instrument": pair.instrument, "trade_id": v.trade_id, "price": res.close_price, "pnl": res.realized_pnl, "reason": p.invalidation}))

    # ------------------------------------------------------------------ emergency controls
    async def _flatten_locked(self, reason: str) -> str:
        trades = await self.broker.get_open_trades()
        if not trades:
            return "No open trades."
        lines, failures = [], 0
        for t in trades:
            try:
                res = await self.broker.close_trade(t.trade_id)
                await self.db.close_trade_record(t.trade_id, res.close_price, res.realized_pnl, reason)
                lines.append(f"closed {t.instrument} #{t.trade_id} PnL {res.realized_pnl}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.exception("failed to close %s", t.trade_id)
                lines.append(f"FAILED to close {t.instrument} #{t.trade_id}: {exc}")
        head = f"Flattened {len(trades) - failures}/{len(trades)} trades." + (" CHECK THE BROKER PLATFORM NOW." if failures else "")
        return head + "\n" + "\n".join(lines)

    async def flatten(self) -> str:
        async with self._lock:
            return await self._flatten_locked("manual_flatten")

    async def kill(self, reason: str) -> str:
        await self.control.kill(reason)  # latch first: no new entry can pass the gate from now on
        async with self._lock:
            report = await self._flatten_locked("kill_switch")
        msg = f"KILL-SWITCH: {reason}\n{report}\nBot is locked until manual restart with --reset-kill."
        await self.notify(msg)
        return msg

    async def pause(self) -> str:
        await self.control.pause()
        return "Paused: no new trades. Existing SL/TP stay active. /resume to continue."

    async def resume(self) -> str:
        _, msg = await self.control.resume(self.clock())
        return msg

    # ------------------------------------------------------------------ reporting / chat
    async def status_text(self) -> str:
        acct = await self.broker.get_account_summary()
        trades = await self.broker.get_open_trades()
        day, _ = await self.control.roll_periods(acct.equity, self.clock())
        pnl = acct.equity - day
        pct = pnl / day * 100 if day else 0.0
        state = self.control.label(self.clock())
        lines = [
            f"State: {state}" + (f" ({self.control.auto_pause_reason})" if state == "PAUSED" and self.control.auto_pause_until and self.clock() < self.control.auto_pause_until else ""),
            f"Balance: {acct.balance:,.2f} {acct.currency}",
            f"Equity: {acct.equity:,.2f} {acct.currency}",
            f"Daily PnL: {pnl:+,.2f} ({pct:+.2f}%)",
            f"Open trades: {len(trades)}",
        ]
        for t in trades:
            lines.append(f"- {t.instrument} {t.side} {abs(t.units):g} @ {t.entry_price} SL {t.stop_loss} TP {t.take_profit} uPnL {t.unrealized_pnl:+.2f}")
        return "\n".join(lines)

    async def chat(self, text: str, history: list[dict]) -> str:
        result = await self.claude.chat(text, history, self.executor)  # read-only tools only
        await self.db.insert_audit(kind="chat", instrument=None, model=result.audit.get("model"), prompt_hash=result.audit.get("prompt_hash"), inputs=result.audit.get("inputs"), tool_calls=result.audit.get("tool_calls"), decision=result.audit.get("decision"), error=result.audit.get("error"))
        return result.text

    async def daily_summary(self) -> None:
        acct = await self.broker.get_account_summary()
        day, _ = await self.control.roll_periods(acct.equity, self.clock())
        start = self.clock().replace(hour=0, minute=0, second=0, microsecond=0)
        recent = await self.db.recent_trades(50)
        opened = sum(1 for t in recent if (t["opened_at"] or "") >= start.isoformat())
        closed = sum(1 for t in recent if (t["closed_at"] or "") >= start.isoformat())
        data = {"balance": round(acct.balance, 2), "equity": round(acct.equity, 2), "daily_pnl": round(acct.equity - day, 2), "trades_opened": opened, "trades_closed": closed, "open_trades": acct.open_trade_count, "bot_state": self.control.label(self.clock())}
        await self.notify(await self.claude.summarize_status(data))


# ============================================================================== process wiring
def build_scheduler(rt: Runtime, timeframe: str, reconciler: Reconciler):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    sched = AsyncIOScheduler(timezone="UTC")
    minute = "0,15,30,45" if timeframe == "M15" else "0"
    # a few seconds after the candle close so the broker has published the closed candle
    sched.add_job(rt.run_cycle, "cron", minute=minute, second=8, id="analysis", max_instances=1, coalesce=True, misfire_grace_time=60)
    sched.add_job(rt.check_locks, "cron", second=30, id="loss_locks", max_instances=1, coalesce=True)
    sched.add_job(reconciler.reconcile_once, "interval", seconds=rt.reconcile_seconds, id="reconcile", max_instances=1, coalesce=True)
    sched.add_job(rt.daily_summary, "cron", hour=21, minute=0, id="daily_summary", max_instances=1, coalesce=True)
    return sched


async def run_agent() -> int:
    from brokers.oanda_adapter import OandaAdapter
    from comms.telegram_bot import TelegramGateway
    from config import load_pairs
    from config.settings import LIVE_ARM_PHRASE, get_settings
    from agent.tools import JsonFeedCalendar

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("starting in %s mode", settings.oanda_env.upper())

    db = Database(settings.database_path)
    await db.connect()
    control = ControlState(db)
    await control.load()

    broker = OandaAdapter(
        settings.oanda_api_token.get_secret_value(),
        settings.oanda_account_id,
        env=settings.oanda_env,
        live_armed=settings.live_trading_armed == LIVE_ARM_PHRASE,
    )
    claude = ClaudeClient(
        api_key=settings.anthropic_api_key.get_secret_value(),
        model_analysis=settings.claude_model_analysis,
        model_light=settings.claude_model_light,
        total_timeout_s=settings.claude_total_timeout_s,
    )
    calendar = JsonFeedCalendar(settings.econ_calendar_url) if settings.econ_calendar_url else StubCalendar()
    holder: dict[str, TelegramGateway] = {}

    async def notify(text: str) -> None:
        gw = holder.get("gw")
        if gw:
            await gw.send_alert(text)
        else:
            log.info("ALERT: %s", text)

    rt = Runtime(broker, db, claude, control, load_pairs(settings.pairs_file), settings.risk_limits(), calendar, notify, settings.account_currency, reconcile_seconds=settings.reconcile_interval_seconds)
    gateway = TelegramGateway(settings.telegram_bot_token.get_secret_value(), settings.telegram_allowed_user_id, rt, db)
    holder["gw"] = gateway
    reconciler = Reconciler(broker, db, on_issue=notify)

    lim = settings.risk_limits()
    await db.set_state("config", json.dumps({
        "mode": settings.oanda_env,
        "timeframe": settings.analysis_timeframe,
        "pairs": list(rt.pairs),
        "limits": {"max_daily_loss_pct": lim.max_daily_loss_pct, "max_weekly_loss_pct": lim.max_weekly_loss_pct, "max_open_positions": lim.max_open_positions, "max_risk_pct": lim.max_risk_pct, "min_confidence": lim.min_confidence},
    }))
    dash = None
    if settings.dashboard_enabled:
        from dashboard.server import DashboardServer

        dash = DashboardServer(settings.database_path, settings.dashboard_host, settings.dashboard_port, settings.dashboard_token.get_secret_value())
        dash.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    scheduler = build_scheduler(rt, settings.analysis_timeframe, reconciler)
    try:
        await gateway.start()
        await reconciler.reconcile_once()  # adopt/verify existing broker state before trading
        await rt.check_locks()
        scheduler.start()
        await notify(f"Agent started in {settings.oanda_env.upper()} mode. State: {control.label()}. Pairs: {', '.join(rt.pairs)}.")
        await stop.wait()
        log.info("shutdown requested")
    finally:
        # Open trades keep their broker-side SL/TP, so stopping the process is safe by design.
        try:
            scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass
        await notify("Agent stopping. Open trades remain protected by their broker-side SL/TP.")
        if dash is not None:
            dash.stop()
        await gateway.stop()
        await broker.aclose()
        await db.close()
    return 0


async def reset_kill() -> int:
    from config.settings import get_settings

    settings = get_settings()
    db = Database(settings.database_path)
    await db.connect()
    control = ControlState(db)
    await control.load()
    was = control.killed
    await control.reset_kill()
    await db.close()
    print("Kill-switch cleared." if was else "Kill-switch was not set.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Autonomous AI Forex trading agent")
    parser.add_argument("--reset-kill", action="store_true", help="clear a latched kill-switch and exit")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(reset_kill() if args.reset_kill else run_agent())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
