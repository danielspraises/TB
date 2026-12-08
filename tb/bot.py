"""Live trading loop.

Once per closed bar per symbol: trail the stop on an open trade, or look for
an entry. Every entry goes through RiskManager.can_open. Errors never crash
the loop; repeated failures halt trading and raise an alert.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .broker.base import Broker
from .risk import RiskManager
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


class Bot:
    def __init__(
        self,
        broker: Broker,
        strategy: TrendBreakout,
        risk: RiskManager,
        cfg: BotConfig,
        alert: Optional[Callable[[str], None]] = None,
    ):
        self.broker = broker
        self.strategy = strategy
        self.risk = risk
        self.cfg = cfg
        self.alert = alert or (lambda msg: None)
        self.specs = {s: broker.symbol_spec(s) for s in cfg.symbols}
        self.last_bar: dict[str, str] = {}
        self.errors = 0
        self.stopped = False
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
            log.info("state restored from %s", path)
        except Exception:
            log.exception("could not read state file; starting fresh")

    def _save_state(self) -> None:
        data = {"risk": self.risk.to_dict(), "last_bar": self.last_bar}
        tmp = Path(self.cfg.state_path + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.cfg.state_path)

    # ---- one cycle -------------------------------------------------------
    def step(self, now: Optional[datetime] = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            account = self.broker.account()
            self.risk.update(account.equity, now)
            positions = self.broker.positions()

            if self.risk.halted:
                if self.cfg.flatten_on_halt and positions and not self.cfg.dry_run:
                    for p in positions:
                        self.broker.close_position(p)
                    self.alert(f"HALT: {self.risk.halt_reason}. Positions flattened.")
                return

            for symbol in self.cfg.symbols:
                self._process_symbol(symbol, account.equity, positions)
            self.errors = 0
        except Exception as exc:
            self.errors += 1
            log.exception("cycle failed (%d/%d)", self.errors, self.cfg.max_consecutive_errors)
            if self.errors >= self.cfg.max_consecutive_errors:
                self.stopped = True
                self.alert(f"Bot stopped after {self.errors} consecutive errors: {exc}")
        finally:
            self._save_state()

    def _process_symbol(self, symbol: str, equity: float, positions: list) -> None:
        candles = self.broker.get_candles(symbol, self.cfg.timeframe, self.strategy.warmup + 50)
        bar_time = str(candles.index[-1])
        if self.last_bar.get(symbol) == bar_time:
            return  # already handled this closed bar
        prep = self.strategy.prepare(candles)
        j = len(prep) - 1
        mine = next((p for p in positions if p.symbol == symbol), None)

        if mine is not None:
            new_stop = self.strategy.trail_stop(prep, j, mine.side, mine.stop)
            if new_stop != mine.stop:
                log.info("%s trail stop %.5f -> %.5f", symbol, mine.stop, new_stop)
                if not self.cfg.dry_run:
                    self.broker.modify_stop(mine, new_stop)
            self.last_bar[symbol] = bar_time
            return

        signal = self.strategy.signal_at(prep, j)
        self.last_bar[symbol] = bar_time
        regime = self.strategy.regime_at(prep, j)
        if regime is not None:
            log.info("%s market regime: %s", symbol, regime.value)
        if signal is None:
            return

        tick = self.broker.get_tick(symbol)
        if tick.ask - tick.bid > self.cfg.max_spread_atr * signal.atr:
            log.info("%s signal skipped: spread too wide", symbol)
            return

        spec = self.specs[symbol]
        entry = tick.ask if signal.side.sign > 0 else tick.bid
        volume = self.risk.size(spec, equity, entry, signal.stop, signal.risk_multiplier)
        ok, reason = self.risk.can_open(
            spec, signal.side, volume, entry, signal.stop, equity, positions, self.specs
        )
        if not ok:
            log.info("%s %s signal rejected by risk: %s", symbol, signal.side.value, reason)
            return

        if self.cfg.dry_run:
            log.info("DRY RUN %s %s %.2f lots stop %.5f", symbol, signal.side.value, volume, signal.stop)
            return
        placed = self.broker.send_market_order(
            symbol, signal.side, volume, signal.stop, signal.take_profit, comment="tb"
        )
        positions.append(placed)
        msg = f"OPEN {symbol} {signal.side.value} {volume} lots @ {placed.entry} stop {signal.stop:.5f}"
        log.info(msg)
        self.alert(msg)

    # ---- main loop -------------------------------------------------------
    def run_forever(self) -> None:
        self.alert("Bot started" + (" (dry run)" if self.cfg.dry_run else ""))
        while not self.stopped:
            if Path(self.cfg.kill_file).exists():
                self._kill()
                break
            self.step()
            time.sleep(self.cfg.poll_seconds)

    def _kill(self) -> None:
        log.warning("kill file found: flattening and stopping")
        if not self.cfg.dry_run:
            for p in self.broker.positions():
                self.broker.close_position(p)
        self.alert("KILL switch used: positions flattened, bot stopped.")
        self.stopped = True
