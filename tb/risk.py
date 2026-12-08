"""Risk manager: position sizing and hard limits.

Every order, live or simulated, must pass through `can_open`. The max-drawdown
halt is sticky: once tripped it stays tripped (and survives restarts via
`to_dict`/`from_dict`) until a human calls `reset_halt`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from .models import Position, Side, SymbolSpec


@dataclass
class RiskConfig:
    risk_per_trade: float = 0.005
    max_open_risk: float = 0.03
    max_positions: int = 3
    max_currency_exposure: int = 2
    daily_loss_limit: float = 0.02
    max_drawdown: float = 0.10


def loss_at_stop(spec: SymbolSpec, volume: float, entry: float, stop: float) -> float:
    """Account-currency loss if the stop is hit (ignores spread/slippage)."""
    return abs(entry - stop) / spec.tick_size * spec.tick_value * volume


class RiskManager:
    def __init__(self, cfg: RiskConfig, equity: float):
        self.cfg = cfg
        self.peak_equity = equity
        self.day: Optional[date] = None
        self.day_start_equity = equity
        self.day_halted = False
        self.halted = False
        self.halt_reason = ""

    # ---- state -----------------------------------------------------------
    def update(self, equity: float, now: datetime) -> None:
        """Call once per cycle with current equity (including open P&L)."""
        today = now.date()
        if today != self.day:
            self.day = today
            self.day_start_equity = equity
            self.day_halted = False

        self.peak_equity = max(self.peak_equity, equity)

        drawdown = (self.peak_equity - equity) / self.peak_equity
        if drawdown >= self.cfg.max_drawdown and not self.halted:
            self.halted = True
            self.halt_reason = f"max drawdown {drawdown:.1%} reached"

        day_loss = (self.day_start_equity - equity) / self.day_start_equity
        if day_loss >= self.cfg.daily_loss_limit:
            self.day_halted = True

    def reset_halt(self, equity: float) -> None:
        """Manual restart after review. Re-bases the peak to current equity."""
        self.halted = False
        self.halt_reason = ""
        self.peak_equity = equity

    def to_dict(self) -> dict:
        return {
            "peak_equity": self.peak_equity,
            "day": self.day.isoformat() if self.day else None,
            "day_start_equity": self.day_start_equity,
            "day_halted": self.day_halted,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }

    def load_dict(self, data: dict) -> None:
        self.peak_equity = data["peak_equity"]
        self.day = date.fromisoformat(data["day"]) if data.get("day") else None
        self.day_start_equity = data["day_start_equity"]
        self.day_halted = data["day_halted"]
        self.halted = data["halted"]
        self.halt_reason = data.get("halt_reason", "")

    # ---- sizing ----------------------------------------------------------
    def size(
        self,
        spec: SymbolSpec,
        equity: float,
        entry: float,
        stop: float,
        risk_multiplier: float = 1.0,
    ) -> float:
        """Lots to risk `risk_per_trade` of equity. Returns 0.0 if the trade
        cannot be sized within the risk budget (never rounds up).

        risk_multiplier (auto mode) can only reduce risk: it is clamped to 1.0.
        """
        per_lot = loss_at_stop(spec, 1.0, entry, stop)
        if per_lot <= 0 or equity <= 0:
            return 0.0
        multiplier = max(0.0, min(1.0, risk_multiplier))
        raw = equity * self.cfg.risk_per_trade * multiplier / per_lot
        steps = math.floor(raw / spec.volume_step + 1e-9)
        volume = min(steps * spec.volume_step, spec.volume_max)
        if volume < spec.volume_min - 1e-12:
            return 0.0
        return round(volume, 8)

    # ---- gate ------------------------------------------------------------
    def can_open(
        self,
        spec: SymbolSpec,
        side: Side,
        volume: float,
        entry: float,
        stop: float,
        equity: float,
        open_positions: list[Position],
        specs: dict[str, SymbolSpec],
    ) -> tuple[bool, str]:
        if self.halted:
            return False, f"halted: {self.halt_reason}"
        if self.day_halted:
            return False, "daily loss limit reached"
        if volume <= 0:
            return False, "volume is zero (stop too wide for risk budget)"
        if any(p.symbol == spec.symbol for p in open_positions):
            return False, "position already open on this symbol"
        if len(open_positions) >= self.cfg.max_positions:
            return False, "max positions reached"

        new_risk = loss_at_stop(spec, volume, entry, stop)
        open_risk = sum(
            loss_at_stop(specs[p.symbol], p.volume, p.entry, p.stop)
            for p in open_positions
            if p.symbol in specs
        )
        if (open_risk + new_risk) / equity > self.cfg.max_open_risk + 1e-12:
            return False, "total open risk cap exceeded"

        exposure: dict[str, int] = {}
        for p in open_positions:
            s = specs.get(p.symbol)
            if s is None:
                continue
            exposure[s.base] = exposure.get(s.base, 0) + p.side.sign
            exposure[s.quote] = exposure.get(s.quote, 0) - p.side.sign
        exposure[spec.base] = exposure.get(spec.base, 0) + side.sign
        exposure[spec.quote] = exposure.get(spec.quote, 0) - side.sign
        worst = max(exposure.items(), key=lambda kv: abs(kv[1]))
        if abs(worst[1]) > self.cfg.max_currency_exposure:
            return False, f"currency exposure limit on {worst[0]}"

        return True, "ok"
