"""Multi-user trading pipeline.

    market data ─► ONE shared Claude analysis per pair per candle ─► TradeProposal (a market-level signal)
                                              │
              for every active user with a connected broker (isolated, concurrent):
                                              ▼
        that user's OWN hard risk gate (their equity, limits, positions, locks) ─► their broker

Safety properties
* Claude never sees user identities, balances or credentials (see `MarketToolExecutor`).
* One user's failure (bad credentials, broker outage, a rejection) never affects another user.
* Effective limits are always clamped to the superadmin's caps (`effective_limits`).
* Per-user and system-wide pause / kill latches; the system latch overrides everyone.
* Live accounts trade only if LIVE_TRADING_ARMED is set in the environment AND the superadmin
  enabled `allow_live`; otherwise they are skipped (and flattened/closed on request regardless).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Protocol

from accounts.repo import AccountsRepo
from accounts.security import TokenVault, VaultError
from accounts.settings_models import SystemSettings, effective_limits
from agent.claude_client import ClaudeClient, plain_alert
from agent.schemas import RiskVerdict, TradeProposal
from agent.tools import EconomicCalendar, MarketToolExecutor, StubCalendar, ToolExecutor
from brokers.base import BrokerInterface, deterministic_client_id
from brokers.reconciler import Reconciler
from engine.market_context import build_snapshot
from engine.risk_gate import AccountState, GateContext, PairSpec, RiskLimits, evaluate, evaluate_loss_locks, quote_to_account_rate
from storage.db import ControlState, Database, UserDb, next_utc_midnight

log = logging.getLogger("fx-agent.orchestrator")

# (broker, env, account_id, secret, on_secret) -> broker. `secret` is the decrypted credential string (an API token for OANDA, a JSON
# token set for cTrader). `on_secret` is an async callback a broker calls when it refreshed its credentials and they must be re-saved.
BrokerFactory = Callable[..., BrokerInterface]
MAX_CONCURRENT_USERS = 5


class Notifier(Protocol):
    async def to_user(self, user_id: int, text: str) -> None: ...
    async def to_admins(self, text: str) -> None: ...


class NullNotifier:
    """Collects messages (tests) / logs them (when Telegram is not running)."""

    def __init__(self) -> None:
        self.user_msgs: list[tuple[int, str]] = []
        self.admin_msgs: list[str] = []

    async def to_user(self, user_id: int, text: str) -> None:
        self.user_msgs.append((user_id, text))
        log.info("ALERT user=%s: %s", user_id, text)

    async def to_admins(self, text: str) -> None:
        self.admin_msgs.append(text)
        log.info("ALERT admins: %s", text)


@dataclass
class UserRuntime:
    user_id: int
    email: str
    env: str
    fingerprint: str
    broker: BrokerInterface
    udb: UserDb
    control: ControlState
    reconciler: Reconciler
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_equity_log: datetime | None = None


class Orchestrator:
    def __init__(
        self,
        db: Database,
        repo: AccountsRepo,
        vault: TokenVault,
        claude: ClaudeClient,
        market_broker: BrokerInterface,
        all_pairs: dict[str, PairSpec],
        broker_factory: BrokerFactory,
        calendar: EconomicCalendar | None = None,
        notifier: Notifier | None = None,
        live_armed: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.db, self.repo, self.vault, self.claude = db, repo, vault, claude
        self.market_broker, self.all_pairs, self.broker_factory = market_broker, all_pairs, broker_factory
        self.calendar = calendar or StubCalendar()
        self.notifier: Notifier = notifier or NullNotifier()
        self.live_armed = live_armed
        self.clock = clock
        self.system_control = ControlState(db, "")
        self._controls: dict[int, ControlState] = {}
        self._runtimes: dict[int, UserRuntime] = {}
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_USERS)

    async def start(self) -> None:
        await self.system_control.load()

    # ------------------------------------------------------------------ settings & runtimes
    async def system_settings(self) -> SystemSettings:
        return await asyncio.to_thread(self.repo.get_system_settings)

    def pairs_for(self, settings: SystemSettings) -> dict[str, PairSpec]:
        return {k: v for k, v in self.all_pairs.items() if k in settings.enabled_pairs}

    async def limits_for(self, user_id: int, settings: SystemSettings) -> RiskLimits:
        user_settings = await asyncio.to_thread(self.repo.get_user_settings, user_id)
        return effective_limits(settings, user_settings)

    async def control_for(self, user_id: int) -> ControlState:
        if user_id not in self._controls:
            cs = ControlState(self.db, f"u{user_id}:")
            await cs.load()
            self._controls[user_id] = cs
        return self._controls[user_id]

    def live_allowed(self, settings: SystemSettings) -> bool:
        return self.live_armed and settings.allow_live and settings.ai_mode == "claude"  # never real money on the test AI

    async def _runtime(self, row: dict, settings: SystemSettings, ignore_live_gate: bool = False) -> UserRuntime | None:
        uid = row["user_id"]
        if row["env"] == "live" and not ignore_live_gate and not self.live_allowed(settings):
            await asyncio.to_thread(self.repo.set_broker_status, uid, "blocked", "live trading is not enabled (administrator setting, or the AI is in test mode)")
            return None
        cached = self._runtimes.get(uid)
        if cached and cached.fingerprint == row["broker_updated_at"]:
            return cached
        try:
            secret = self.vault.decrypt(row["token_enc"])

            async def on_secret(new_secret: str, _uid=uid) -> None:
                await asyncio.to_thread(self.repo.update_broker_secret, _uid, self.vault.encrypt(new_secret))

            broker = self.broker_factory(row.get("broker", "oanda"), row["env"], row["oanda_account_id"], secret, on_secret)
        except (VaultError, Exception) as exc:  # noqa: BLE001
            log.error("cannot build broker for user %s: %s", uid, exc)
            await asyncio.to_thread(self.repo.set_broker_status, uid, "error", str(exc))
            return None
        if cached:
            await self._close_runtime(cached)
        udb = self.db.for_user(uid)

        async def on_issue(msg: str, _uid=uid) -> None:
            await self.notifier.to_user(_uid, msg)
            await self.notifier.to_admins(f"[user {row['email']}] {msg}")

        rt = UserRuntime(uid, row["email"], row["env"], row["broker_updated_at"], broker, udb, await self.control_for(uid), Reconciler(broker, udb, on_issue=on_issue))
        self._runtimes[uid] = rt
        return rt

    async def active_runtimes(self, settings: SystemSettings, ignore_live_gate: bool = False) -> list[UserRuntime]:
        rows = await asyncio.to_thread(self.repo.list_tradable_users)
        seen = {r["user_id"] for r in rows}
        for uid in [u for u in self._runtimes if u not in seen]:  # broker disconnected / user disabled
            await self._close_runtime(self._runtimes.pop(uid))
        out = []
        for row in rows:
            rt = await self._runtime(row, settings, ignore_live_gate)
            if rt is not None:
                out.append(rt)
        return out

    async def runtime_for_user(self, user_id: int, ignore_live_gate: bool = False) -> UserRuntime | None:
        settings = await self.system_settings()
        rows = await asyncio.to_thread(self.repo.list_tradable_users)
        row = next((r for r in rows if r["user_id"] == user_id), None)
        return await self._runtime(row, settings, ignore_live_gate) if row else None

    async def _close_runtime(self, rt: UserRuntime) -> None:
        try:
            await rt.broker.aclose()
        except Exception:  # noqa: BLE001
            log.debug("error closing broker", exc_info=True)

    async def invalidate_user(self, user_id: int) -> None:
        """Call after credentials change or a user is removed/disabled."""
        rt = self._runtimes.pop(user_id, None)
        if rt:
            await self._close_runtime(rt)

    async def shutdown(self) -> None:
        for rt in list(self._runtimes.values()):
            await self._close_runtime(rt)
        self._runtimes.clear()

    # ------------------------------------------------------------------ analysis cycle
    async def run_cycle(self, force: bool = False) -> None:
        """Scheduled on every quarter hour; analyses only on the configured candle close."""
        settings = await self.system_settings()
        now = self.clock()
        if not force and settings.analysis_timeframe == "H1" and now.minute != 0:
            return
        for instrument in self.pairs_for(settings):
            try:
                await self.analyze_pair(instrument)
            except Exception:  # noqa: BLE001 - one pair failing must not stop the others
                log.exception("analysis of %s failed", instrument)
        try:
            await self.db.set_state("last_cycle_at", self.clock().isoformat())
        except Exception:  # noqa: BLE001
            log.exception("could not record last cycle time")

    async def analyze_pair(self, instrument: str) -> dict[int, RiskVerdict] | None:
        settings = await self.system_settings()
        pairs = self.pairs_for(settings)
        if instrument not in pairs or self.system_control.killed or self.system_control.is_paused(self.clock()):
            return None
        runtimes = await self.active_runtimes(settings)
        if not runtimes:
            return None  # no accounts to trade for: don't spend an LLM call
        pair = pairs[instrument]
        snapshot = await build_snapshot(self.market_broker, pair, self.clock())
        executor = MarketToolExecutor(self.market_broker, self.db, pairs, self.calendar)
        result = await self.claude.propose_trade(snapshot, executor)
        proposal = result.proposal
        a = result.audit
        audit_id = await self.db.insert_audit(kind=a.get("kind", "proposal"), instrument=a.get("instrument"), model=a.get("model"), prompt_hash=a.get("prompt_hash"), inputs=a.get("inputs"), tool_calls=a.get("tool_calls"), decision=a.get("decision"), error=a.get("error"))
        if proposal.action == "HOLD":
            log.info("%s HOLD (%s)", instrument, proposal.thesis)
            return None

        primary = snapshot.timeframes["H1"]
        atr, signal_time = primary.atr_14 or 0.0, primary.candle_time.isoformat()

        async def one(rt: UserRuntime) -> tuple[int, RiskVerdict | None]:
            async with self._sem:
                try:
                    return rt.user_id, await self._apply(rt, proposal, pair, atr, signal_time, audit_id, settings)
                except Exception:  # noqa: BLE001 - isolate users from each other
                    log.exception("user %s: applying %s failed", rt.user_id, instrument)
                    return rt.user_id, None

        return {uid: v for uid, v in await asyncio.gather(*(one(rt) for rt in runtimes)) if v is not None}

    # ------------------------------------------------------------------ per-user application
    async def _apply(self, rt: UserRuntime, proposal: TradeProposal, pair: PairSpec, atr: float, signal_time: str, audit_id: int, settings: SystemSettings) -> RiskVerdict | None:
        async with rt.lock:
            await self._check_locks_locked(rt, settings)
            if rt.control.killed:
                return None
            verdict = await self._gate(rt, proposal, pair, atr, settings)
            await self.db.insert_verdict(audit_id, rt.user_id, verdict.model_dump(mode="json"), verdict.approved)
            if verdict.trigger:
                await self._apply_trigger_locked(rt, verdict.trigger, "; ".join(verdict.reasons) or verdict.trigger)
            if not verdict.approved:
                log.info("user %s %s %s REJECTED: %s", rt.user_id, pair.instrument, proposal.action, verdict.reasons)
                return verdict
            try:
                await self._execute(rt, proposal, verdict, pair, signal_time, audit_id)
                await self.db.mark_verdict_executed(audit_id, rt.user_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("user %s: broker execution failed", rt.user_id)
                await self.db.mark_verdict_executed(audit_id, rt.user_id, error=str(exc)[:300])
                await self.notifier.to_user(rt.user_id, f"Order for {pair.instrument} failed: {exc}")
            return verdict

    async def _gate(self, rt: UserRuntime, p: TradeProposal, pair: PairSpec, atr: float, settings: SystemSettings) -> RiskVerdict:
        now = self.clock()
        quote = (await rt.broker.get_pricing([pair.instrument]))[pair.instrument]
        acct = await rt.broker.get_account_summary()
        day, week = await rt.control.roll_periods(acct.equity, now)
        open_trades = await rt.broker.get_open_trades()
        events = await self.calendar.upcoming([pair.base, pair.quote], 1, now)
        try:
            rate = quote_to_account_rate(pair.instrument, acct.currency, quote.mid)
        except ValueError as exc:
            return RiskVerdict(approved=False, action=p.action, instrument=p.instrument, reasons=[f"currency conversion: {exc}"])
        ctx = GateContext(
            now=now,
            pair=pair,
            account=AccountState(acct.equity, day, week, acct.currency),
            quote=quote,
            atr=atr,
            open_trades=open_trades,
            paused=self.system_control.is_paused(now) or rt.control.is_paused(now),
            killed=self.system_control.killed or rt.control.killed,
            quote_to_account_rate=rate,
            limits=await self.limits_for(rt.user_id, settings),
            events=events,
        )
        return evaluate(p, ctx)

    async def _execute(self, rt: UserRuntime, p: TradeProposal, v: RiskVerdict, pair: PairSpec, signal_time: str, audit_id: int) -> None:
        uid, udb = rt.user_id, rt.udb
        if p.action in ("OPEN_LONG", "OPEN_SHORT"):
            assert v.stop_loss_price and v.take_profit_price and v.units >= 1  # guaranteed by the gate
            units = v.units if v.side == "LONG" else -v.units
            cid = deterministic_client_id(pair.instrument, v.side or "", signal_time, f"{p.fingerprint()}|u{uid}")
            res = await rt.broker.place_market_order_with_sl_tp(pair.instrument, units, v.stop_loss_price, v.take_profit_price, cid)
            await udb.insert_trade({
                "broker_trade_id": res.trade_id, "client_order_id": cid, "instrument": pair.instrument, "side": v.side,
                "units": abs(res.units), "entry_price": res.fill_price, "stop_loss": v.stop_loss_price, "take_profit": v.take_profit_price,
                "opened_at": self.clock(), "thesis": p.thesis, "invalidation": p.invalidation, "confidence": p.confidence, "audit_id": audit_id, "source": "agent",
            })
            data = {"side": v.side, "instrument": pair.instrument, "units": abs(res.units), "entry": res.fill_price, "stop_loss": v.stop_loss_price, "take_profit": v.take_profit_price, "risk_pct": round(v.risk_pct or 0, 3), "confidence": p.confidence, "thesis": p.thesis}
            await self.notifier.to_user(uid, await self.claude.format_alert("TRADE_OPENED", data))
        elif p.action == "ADJUST_STOP":
            await rt.broker.modify_trade_sl(v.trade_id, v.new_stop_price)
            await udb.update_trade_stop(v.trade_id, v.new_stop_price)
            await self.notifier.to_user(uid, await self.claude.format_alert("STOP_ADJUSTED", {"instrument": pair.instrument, "trade_id": v.trade_id, "new_stop": v.new_stop_price}))
        elif p.action == "CLOSE":
            res = await rt.broker.close_trade(v.trade_id)
            await udb.close_trade_record(v.trade_id, res.close_price, res.realized_pnl, "agent_close")
            await self.notifier.to_user(uid, await self.claude.format_alert("TRADE_CLOSED", {"instrument": pair.instrument, "trade_id": v.trade_id, "price": res.close_price, "pnl": res.realized_pnl, "reason": p.invalidation}))

    # ------------------------------------------------------------------ loss locks (independent of Claude)
    async def check_locks(self, rt: UserRuntime, settings: SystemSettings | None = None) -> str | None:
        async with rt.lock:
            return await self._check_locks_locked(rt, settings or await self.system_settings())

    async def check_locks_all(self) -> None:
        settings = await self.system_settings()

        async def one(rt: UserRuntime) -> None:
            async with self._sem:
                try:
                    await self.check_locks(rt, settings)
                except Exception:  # noqa: BLE001
                    log.exception("lock check failed for user %s", rt.user_id)

        await asyncio.gather(*(one(rt) for rt in await self.active_runtimes(settings)))

    async def _check_locks_locked(self, rt: UserRuntime, settings: SystemSettings) -> str | None:
        now = self.clock()
        acct = await rt.broker.get_account_summary()
        day, week = await rt.control.roll_periods(acct.equity, now)
        await self._publish_account(rt, acct, day, week, now)
        if rt.control.killed:
            return None
        lock = evaluate_loss_locks(AccountState(acct.equity, day, week, acct.currency), await self.limits_for(rt.user_id, settings))
        if lock is None:
            return None
        await self._apply_trigger_locked(rt, lock.trigger, lock.detail)
        return lock.trigger

    async def _publish_account(self, rt: UserRuntime, acct, day: float, week: float, now: datetime) -> None:
        """Snapshot for the web dashboard. Failures are logged, never raised."""
        try:
            trades = await rt.broker.get_open_trades()
            snap = {
                "ts": now.isoformat(), "balance": acct.balance, "equity": acct.equity, "unrealized_pnl": acct.unrealized_pnl, "currency": acct.currency,
                "day_start_equity": day, "week_start_equity": week, "env": rt.env,
                "open_trades": [
                    {"trade_id": t.trade_id, "instrument": t.instrument, "side": t.side, "units": abs(t.units), "entry": t.entry_price, "stop_loss": t.stop_loss, "take_profit": t.take_profit, "unrealized_pnl": t.unrealized_pnl, "opened_at": t.open_time.isoformat() if t.open_time else None}
                    for t in trades
                ],
            }
            await self.db.set_state(f"u{rt.user_id}:account", json.dumps(snap))
            if rt.last_equity_log is None or (now - rt.last_equity_log).total_seconds() >= 300:
                await rt.udb.log_equity(now, acct.equity, acct.balance)
                rt.last_equity_log = now
        except Exception:  # noqa: BLE001
            log.exception("could not publish account snapshot for user %s", rt.user_id)

    async def _apply_trigger_locked(self, rt: UserRuntime, trigger: str, detail: str) -> None:
        now = self.clock()
        if trigger == "KILL":
            if not rt.control.killed:
                reason = f"weekly loss limit: {detail}"
                await rt.control.kill(reason)
                report = await self._flatten_locked(rt, "kill_switch")
                msg = f"KILL-SWITCH on your account: {reason}\n{report}\nTrading is locked until an administrator resets it."
                await self.notifier.to_user(rt.user_id, msg)
                await self.notifier.to_admins(f"KILL-SWITCH for {rt.email}: {reason}")
        elif trigger == "PAUSE_DAY":
            if not (rt.control.auto_pause_until and now < rt.control.auto_pause_until):
                until = next_utc_midnight(now)
                await rt.control.auto_pause(until, detail)
                await self.notifier.to_user(rt.user_id, f"AUTO-PAUSE: {detail}. No new trades until {until:%Y-%m-%d %H:%M} UTC. Open trades keep their SL/TP.")

    # ------------------------------------------------------------------ reconciliation, summaries
    async def reconcile_all(self) -> None:
        settings = await self.system_settings()

        async def one(rt: UserRuntime) -> None:
            async with self._sem:
                try:
                    await rt.reconciler.reconcile_once()
                except Exception:  # noqa: BLE001
                    log.exception("reconcile failed for user %s", rt.user_id)

        await asyncio.gather(*(one(rt) for rt in await self.active_runtimes(settings)))

    async def daily_summary(self) -> None:
        settings = await self.system_settings()
        for rt in await self.active_runtimes(settings):
            try:
                acct = await rt.broker.get_account_summary()
                day, _ = await rt.control.roll_periods(acct.equity, self.clock())
                recent = await rt.udb.recent_trades(50)
                start = self.clock().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
                data = {"balance": round(acct.balance, 2), "equity": round(acct.equity, 2), "daily_pnl": round(acct.equity - day, 2), "trades_opened": sum(1 for t in recent if (t["opened_at"] or "") >= start), "trades_closed": sum(1 for t in recent if (t["closed_at"] or "") >= start), "open_trades": acct.open_trade_count, "bot_state": self.label_for(rt)}
                await self.notifier.to_user(rt.user_id, await self.claude.summarize_status(data))
            except Exception:  # noqa: BLE001
                log.exception("daily summary failed for user %s", rt.user_id)

    # ------------------------------------------------------------------ user controls
    def label_for(self, rt_or_control) -> str:
        control = rt_or_control.control if isinstance(rt_or_control, UserRuntime) else rt_or_control
        now = self.clock()
        if self.system_control.killed or control.killed:
            return "KILLED"
        return "PAUSED" if self.system_control.is_paused(now) or control.is_paused(now) else "ACTIVE"

    async def pause_user(self, user_id: int) -> str:
        await (await self.control_for(user_id)).pause()
        return "Paused: no new trades on your account. Existing SL/TP stay active."

    async def resume_user(self, user_id: int) -> str:
        if self.system_control.killed:
            return "The whole system is stopped by the administrator."
        ok, msg = await (await self.control_for(user_id)).resume(self.clock())
        return msg

    async def reset_user_kill(self, user_id: int) -> None:
        await (await self.control_for(user_id)).reset_kill()

    async def _flatten_locked(self, rt: UserRuntime, reason: str) -> str:
        trades = await rt.broker.get_open_trades()
        if not trades:
            return "No open trades."
        lines, failures = [], 0
        for t in trades:
            try:
                res = await rt.broker.close_trade(t.trade_id)
                await rt.udb.close_trade_record(t.trade_id, res.close_price, res.realized_pnl, reason)
                lines.append(f"closed {t.instrument} #{t.trade_id} PnL {res.realized_pnl}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.exception("user %s: failed to close %s", rt.user_id, t.trade_id)
                lines.append(f"FAILED to close {t.instrument} #{t.trade_id}: {exc}")
        head = f"Flattened {len(trades) - failures}/{len(trades)} trades." + (" CHECK THE BROKER PLATFORM NOW." if failures else "")
        return head + "\n" + "\n".join(lines)

    async def flatten_user(self, user_id: int, reason: str = "manual_flatten") -> str:
        rt = await self.runtime_for_user(user_id, ignore_live_gate=True)  # closing is always allowed
        if rt is None:
            return "No broker is connected."
        async with rt.lock:
            return await self._flatten_locked(rt, reason)

    async def kill_user(self, user_id: int, reason: str) -> str:
        control = await self.control_for(user_id)
        await control.kill(reason)  # latch first
        report = await self.flatten_user(user_id, "kill_switch")
        msg = f"KILL-SWITCH on your account: {reason}\n{report}"
        await self.notifier.to_user(user_id, msg)
        return msg

    async def kill_all(self, reason: str) -> str:
        await self.system_control.kill(reason)  # latch first: no entry can pass any gate from now on
        settings = await self.system_settings()
        reports = []
        for rt in await self.active_runtimes(settings, ignore_live_gate=True):
            async with rt.lock:
                report = await self._flatten_locked(rt, "kill_switch")
            reports.append(f"{rt.email}: {report.splitlines()[0]}")
            await self.notifier.to_user(rt.user_id, f"SYSTEM KILL-SWITCH: {reason}\n{report}")
        msg = f"SYSTEM KILL-SWITCH: {reason}\n" + ("\n".join(reports) or "No connected accounts.") + "\nLocked until an administrator resets it."
        await self.notifier.to_admins(msg)
        return msg

    async def reset_system_kill(self) -> None:
        await self.system_control.reset_kill()

    async def pause_all(self) -> str:
        await self.system_control.pause()
        return "System paused: no new trades for any account. SL/TP stay active."

    async def resume_all(self) -> str:
        ok, msg = await self.system_control.resume(self.clock())
        return msg

    async def verify_broker(self, broker_name: str, env: str, account_id: str, secret: str):
        """Check credentials by asking the broker for the account summary. Raises on failure."""
        settings = await self.system_settings()
        if env == "live" and not self.live_allowed(settings):
            raise PermissionError("live trading is not enabled on this system (it needs the real Claude AI mode)")
        broker = self.broker_factory(broker_name, env, account_id, secret, None)
        try:
            return await broker.get_account_summary()
        finally:
            await broker.aclose()

    # ------------------------------------------------------------------ reporting / chat
    async def status_text(self, user_id: int) -> str:
        rt = await self.runtime_for_user(user_id, ignore_live_gate=True)
        control = await self.control_for(user_id)
        if rt is None:
            return f"State: {self.label_for(control)}\nNo broker is connected. Connect your trading account in the web app."
        acct = await rt.broker.get_account_summary()
        trades = await rt.broker.get_open_trades()
        day, _ = await rt.control.roll_periods(acct.equity, self.clock())
        pnl = acct.equity - day
        pct = pnl / day * 100 if day else 0.0
        state = self.label_for(rt)
        reason = ""
        if state == "PAUSED" and rt.control.auto_pause_until and self.clock() < rt.control.auto_pause_until:
            reason = f" ({rt.control.auto_pause_reason})"
        lines = [f"State: {state}{reason}", f"Balance: {acct.balance:,.2f} {acct.currency}", f"Equity: {acct.equity:,.2f} {acct.currency}", f"Daily PnL: {pnl:+,.2f} ({pct:+.2f}%)", f"Open trades: {len(trades)}"]
        for t in trades:
            lines.append(f"- {t.instrument} {t.side} {abs(t.units):g} @ {t.entry_price} SL {t.stop_loss} TP {t.take_profit} uPnL {t.unrealized_pnl:+.2f}")
        return "\n".join(lines)

    async def chat(self, user_id: int, text: str, history: list[dict]) -> str:
        rt = await self.runtime_for_user(user_id, ignore_live_gate=True)
        if rt is None:
            return "Connect your trading account in the web app first, then I can look at your account."
        settings = await self.system_settings()
        executor = ToolExecutor(rt.broker, rt.udb, self.pairs_for(settings), self.calendar, rt.control)  # this user's data only, read-only tools
        result = await self.claude.chat(text, history, executor)
        a = result.audit
        await rt.udb.insert_audit(kind="chat", instrument=None, model=a.get("model"), prompt_hash=a.get("prompt_hash"), inputs=a.get("inputs"), tool_calls=a.get("tool_calls"), decision=a.get("decision"), error=a.get("error"))
        return result.text
