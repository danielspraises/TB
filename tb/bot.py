"""Live trading loop.

Once per closed bar per symbol: trail the stop on an open trade, or look for
an entry. Every entry goes through RiskManager.can_open. Errors never crash
the loop; repeated failures halt trading and raise an alert.

Every cycle the bot also publishes a status snapshot (heartbeat) and
plain-language events for the dashboard (see status.py).

Control files (checked every cycle, created by you or by the dashboard):
  PAUSE  keep managing open trades but open no new ones; delete to resume
  KILL   close every position the bot opened, then stop; consumed once handled
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import __version__
from .broker.base import Broker
from .risk import RiskManager
from .status import REGIME_TEXT, NullStatus, iso
from .strategy import TrendBreakout

log = logging.getLogger("tb.bot")


@dataclass
class BotConfig:
    symbols: list[str]
    timeframe: str = "H4"
    poll_seconds: int = 30
    max_spread_atr: float = 0.15
    dry_run: bool = True
    flatten_on_halt: bool = True
    max_consecutive_errors: int = 5
    state_path: str = "state.json"
    kill_file: str = "KILL"
    pause_file: str = "PAUSE"


def _lots(volume: float) -> str:
    return f"{round(volume, 3):g}"


class Bot:
    def __init__(
        self,
        broker: Broker,
        strategy: TrendBreakout,
        risk: RiskManager,
        cfg: BotConfig,
        alert: Optional[Callable[[str], None]] = None,
        status=None,
        config_hash: str = "",
    ):
        self.broker = broker
        self.strategy = strategy
        self.risk = risk
        self.cfg = cfg
        self.alert = alert or (lambda msg: None)
        self.status = status or NullStatus()
        self.config_hash = config_hash
        self.specs = {s: broker.symbol_spec(s) for s in cfg.symbols}
        self.last_bar: dict[str, str] = {}
        self.errors = 0
        self.stopped = False
        self.stop_reason = ""
        self.paused = False
        self.last_error: Optional[str] = None
        self.account = None
        self.positions: list = []
        self.started_at = datetime.now(timezone.utc)
        self.now = self.started_at
        self.symbol_info: dict[str, dict] = {
            s: {"regime": None, "last_bar": None, "checked_at": None} for s in cfg.symbols
        }
        self._prev_tickets: dict = {}
        self._day_limit_noted: Optional[date] = None
        self._halt_noted = False
        self._load_state()

    # ---- persistence -----------------------------------------------------
    def _load_state(self) -> None:
        path = Path(self.cfg.state_path)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            self.risk.load_dict(data["risk"])
            self.last_bar = data.get("last_bar", {})
            for sym, bar in self.last_bar.items():
                if sym in self.symbol_info:
                    self.symbol_info[sym]["last_bar"] = bar
            log.info("state restored from %s", path)
        except Exception:
            log.exception("could not read state file; starting fresh")

    def _save_state(self) -> None:
        data = {"risk": self.risk.to_dict(), "last_bar": self.last_bar}
        tmp = Path(self.cfg.state_path + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.cfg.state_path)

    # ---- helpers for the dashboard --------------------------------------
    def _event(self, kind: str, msg: str, symbol: Optional[str] = None, level: str = "info") -> None:
        self.status.event(kind, msg, symbol=symbol, level=level, now=self.now)

    def _price(self, symbol: str, value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        spec = self.specs.get(symbol)
        return round(value, spec.digits if spec else 5)

    def _publish(self) -> None:
        acc, r = self.account, self.risk
        risk_info = {
            "halted": r.halted,
            "halt_reason": r.halt_reason,
            "day_halted": r.day_halted,
            "peak_equity": r.peak_equity,
            "drawdown": None,
            "day_change": None,
            "max_drawdown_limit": r.cfg.max_drawdown,
            "daily_loss_limit": r.cfg.daily_loss_limit,
            "risk_per_trade": r.cfg.risk_per_trade,
        }
        if acc is not None:
            risk_info["drawdown"] = max(0.0, (r.peak_equity - acc.equity) / r.peak_equity)
            if r.day_start_equity:
                risk_info["day_change"] = (acc.equity - r.day_start_equity) / r.day_start_equity
        self.status.snapshot({
            "version": __version__,
            "pid": os.getpid(),
            "started_at": iso(self.started_at),
            "heartbeat": iso(self.now),
            "poll_seconds": self.cfg.poll_seconds,
            "mode": self.strategy.mode,
            "dry_run": self.cfg.dry_run,
            "paused": self.paused,
            "stopped": self.stopped,
            "stop_reason": self.stop_reason,
            "config_hash": self.config_hash,
            "timeframe": self.cfg.timeframe,
            "symbols": self.symbol_info,
            "account": None if acc is None else {
                "equity": acc.equity, "balance": acc.balance,
                "currency": acc.currency, "is_demo": acc.is_demo,
                "simulated": acc.simulated,
            },
            "risk": risk_info,
            "positions": [
                {"ticket": str(p.ticket), "symbol": p.symbol, "side": p.side.value,
                 "volume": round(p.volume, 3), "entry": self._price(p.symbol, p.entry),
                 "stop": self._price(p.symbol, p.stop),
                 "take_profit": self._price(p.symbol, p.take_profit)}
                for p in self.positions
            ],
            "errors": self.errors,
            "max_errors": self.cfg.max_consecutive_errors,
            "last_error": self.last_error,
        })
        if acc is not None:
            self.status.equity(self.now, acc.equity)

    def _note_limits(self) -> None:
        r = self.risk
        if r.halted and not self._halt_noted:
            self._halt_noted = True
            self._event("halt", f"Trading halted: {r.halt_reason}. It stays halted until you review "
                        "what happened and reset it.", level="error")
        if r.day_halted and self._day_limit_noted != r.day:
            self._day_limit_noted = r.day
            self._event("limit", "Daily loss limit reached: no new trades until tomorrow.",
                        level="warn")

    def _note_closed(self, positions: list) -> None:
        current = {p.ticket: p.symbol for p in positions}
        for ticket, symbol in self._prev_tickets.items():
            if ticket not in current:
                self._event("closed", f"{symbol}: position closed (stop-loss, trailing stop or "
                            "take-profit was hit).", symbol=symbol, level="trade")
        self._prev_tickets = current

    # ---- one cycle -------------------------------------------------------
    def step(self, now: Optional[datetime] = None) -> None:
        self.now = now or datetime.now(timezone.utc)
        paused = Path(self.cfg.pause_file).exists()
        if paused != self.paused:
            self.paused = paused
            if paused:
                self._event("pause", "Paused: open trades are still managed, but no new trades "
                            "will be opened.", level="warn")
            else:
                self._event("resume", "Resumed: the bot can open new trades again.")
        try:
            account = self.broker.account()
            self.account = account
            self.risk.update(account.equity, self.now)
            self._note_limits()
            positions = self.broker.positions()
            self.positions = positions
            self._note_closed(positions)

            if self.risk.halted:
                if self.cfg.flatten_on_halt and positions and not self.cfg.dry_run:
                    for p in positions:
                        self.broker.close_position(p)
                    self.positions = []
                    self._prev_tickets = {}
                    self._event("halt", "All open positions were closed because trading is halted.",
                                level="error")
                    self.alert(f"HALT: {self.risk.halt_reason}. Positions flattened.")
                return

            for symbol in self.cfg.symbols:
                self._process_symbol(symbol, account.equity, positions)
            self.errors = 0
            self.last_error = None
        except Exception as exc:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("cycle failed (%d/%d)", self.errors, self.cfg.max_consecutive_errors)
            self._event("error", f"Problem during this check ({self.errors} of "
                        f"{self.cfg.max_consecutive_errors}): {exc}", level="error")
            if self.errors >= self.cfg.max_consecutive_errors:
                self.stopped = True
                self.stop_reason = (f"Stopped after {self.errors} failed checks in a row. "
                                    f"Last problem: {exc}")
                self.alert(f"Bot stopped after {self.errors} consecutive errors: {exc}")
        finally:
            self._save_state()
            self._publish()

    def _process_symbol(self, symbol: str, equity: float, positions: list) -> None:
        candles = self.broker.get_candles(symbol, self.cfg.timeframe, self.strategy.warmup + 50)
        bar_time = str(candles.index[-1])
        if self.last_bar.get(symbol) == bar_time:
            return  # already handled this closed bar
        prep = self.strategy.prepare(candles)
        j = len(prep) - 1
        mine = next((p for p in positions if p.symbol == symbol), None)
        regime = self.strategy.regime_at(prep, j)
        d = self.specs[symbol].digits
        info = self.symbol_info[symbol]
        info.update(regime=regime.value if regime else None, last_bar=bar_time,
                    checked_at=iso(self.now))
        tf = self.cfg.timeframe

        if mine is not None:
            new_stop = self.strategy.trail_stop(prep, j, mine.side, mine.stop)
            if new_stop != mine.stop:
                log.info("%s trail stop %.5f -> %.5f", symbol, mine.stop, new_stop)
                self._event("trail", f"{symbol}: moved the stop from {mine.stop:.{d}f} to "
                            f"{new_stop:.{d}f} to lock in more of the move.", symbol=symbol)
                if not self.cfg.dry_run:
                    self.broker.modify_stop(mine, new_stop)
            else:
                self._event("check", f"{symbol}: new {tf} bar, holding the open trade.", symbol=symbol)
            self.last_bar[symbol] = bar_time
            return

        signal = self.strategy.signal_at(prep, j)
        self.last_bar[symbol] = bar_time
        if regime is not None:
            log.info("%s market regime: %s", symbol, regime.value)
        why = f" ({REGIME_TEXT[regime.value]})" if regime else ""
        if signal is None:
            self._event("check", f"{symbol}: new {tf} bar checked, no trade signal{why}.", symbol=symbol)
            return

        if self.paused:
            self._event("skip", f"{symbol}: {signal.side.value} signal ignored because the bot is "
                        "paused.", symbol=symbol, level="warn")
            return

        tick = self.broker.get_tick(symbol)
        if tick.ask - tick.bid > self.cfg.max_spread_atr * signal.atr:
            log.info("%s signal skipped: spread too wide", symbol)
            self._event("skip", f"{symbol}: {signal.side.value} signal skipped because the spread "
                        "is too wide right now.", symbol=symbol, level="warn")
            return

        spec = self.specs[symbol]
        entry = tick.ask if signal.side.sign > 0 else tick.bid
        volume = self.risk.size(spec, equity, entry, signal.stop, signal.risk_multiplier)
        ok, reason = self.risk.can_open(
            spec, signal.side, volume, entry, signal.stop, equity, positions, self.specs
        )
        if not ok:
            log.info("%s %s signal rejected by risk: %s", symbol, signal.side.value, reason)
            self._event("skip", f"{symbol}: {signal.side.value} signal blocked by a risk rule: "
                        f"{reason}.", symbol=symbol, level="warn")
            return

        verb = "buy" if signal.side.sign > 0 else "sell"
        if self.cfg.dry_run:
            log.info("DRY RUN %s %s %.2f lots stop %.5f", symbol, signal.side.value, volume, signal.stop)
            self._event("practice", f"Practice only: would {verb} {_lots(volume)} lots of {symbol} with "
                        f"stop {signal.stop:.{d}f}. No order was sent.", symbol=symbol, level="trade")
            return
        placed = self.broker.send_market_order(
            symbol, signal.side, volume, signal.stop, signal.take_profit, comment="tb"
        )
        positions.append(placed)
        self._prev_tickets[placed.ticket] = symbol
        msg = f"OPEN {symbol} {signal.side.value} {volume} lots @ {placed.entry} stop {signal.stop:.5f}"
        log.info(msg)
        self._event("open", f"Opened a {verb}: {_lots(volume)} lots of {symbol} at "
                    f"{placed.entry:.{d}f}, stop {signal.stop:.{d}f}.", symbol=symbol, level="trade")
        self.alert(msg)

    # ---- main loop -------------------------------------------------------
    def run_forever(self) -> None:
        self.now = datetime.now(timezone.utc)
        kill = Path(self.cfg.kill_file)
        if kill.exists():  # leftover from an earlier session: starting the bot is a fresh decision
            kill.unlink(missing_ok=True)
            self._event("info", "Ignored an old stop request left over from last time.", level="warn")
        where = "practice mode, no orders will be sent" if self.cfg.dry_run else "orders are enabled"
        self._event("start", f"Bot started in {self.strategy.mode} mode ({where}).")
        self.alert("Bot started" + (" (dry run)" if self.cfg.dry_run else ""))
        try:
            while not self.stopped:
                if Path(self.cfg.kill_file).exists():
                    self._kill()
                    break
                self.step()
                if self.stopped:
                    break
                time.sleep(self.cfg.poll_seconds)
        except KeyboardInterrupt:
            self.stop_reason = self.stop_reason or "Stopped by you (Ctrl+C)."
        finally:
            self.stopped = True
            self.stop_reason = self.stop_reason or "Stopped."
            self.now = datetime.now(timezone.utc)
            self._event("stop", f"Bot stopped. {self.stop_reason}", level="warn")
            self._publish()

    def _kill(self) -> None:
        log.warning("kill file found: flattening and stopping")
        self.now = datetime.now(timezone.utc)
        closed = 0
        if not self.cfg.dry_run:
            for p in self.broker.positions():
                self.broker.close_position(p)
                closed += 1
        Path(self.cfg.kill_file).unlink(missing_ok=True)
        self.positions = []
        self.stop_reason = (f"Emergency stop: closed {closed} position(s) and stopped."
                            if not self.cfg.dry_run else "Emergency stop (practice mode: nothing to close).")
        self._event("kill", self.stop_reason, level="error")
        self.alert("KILL switch used: positions flattened, bot stopped.")
        self.stopped = True
