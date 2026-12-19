"""Settings that live in the database and are edited from the web UI.

Division of labour
* Environment (.env): secrets and infrastructure only (API keys, encryption key, ports).
* System settings: edited by the superadmin. They define hard CAPS that no user can exceed.
* User settings: each user may tighten their own risk inside those caps.

`effective_limits` is the only place the two are combined, and it clamps defensively so a bad
stored value can never loosen the system caps.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from engine.risk_gate import RiskLimits

MODEL_NAME = r"^claude-[a-z0-9][a-z0-9.\-]{2,60}$"


class SystemSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # hard caps for every user
    risk_pct_cap: float = Field(default=0.5, ge=0.05, le=2.0, description="max risk per trade, % of equity")
    daily_loss_pct_cap: float = Field(default=2.0, ge=0.25, le=10.0)
    weekly_loss_pct_cap: float = Field(default=5.0, ge=0.5, le=25.0)
    max_open_positions_cap: int = Field(default=3, ge=1, le=10)
    min_confidence_floor: float = Field(default=0.70, ge=0.5, le=0.95)
    # market / safety
    max_data_age_seconds: float = Field(default=120.0, ge=10.0, le=600.0)
    news_blackout_minutes: float = Field(default=30.0, ge=0.0, le=240.0)
    analysis_timeframe: Literal["M15", "H1"] = "H1"
    enabled_pairs: list[str] = Field(default_factory=lambda: ["EUR_USD", "GBP_USD", "USD_JPY"])
    # AI: "claude" calls the paid Anthropic API; the test modes are free and never trade real money
    ai_mode: Literal["claude", "test_rules", "test_hold"] = "test_rules"
    claude_model_analysis: str = Field(default="claude-sonnet-5-5", pattern=MODEL_NAME)
    claude_model_light: str = Field(default="claude-haiku-5-5", pattern=MODEL_NAME)
    claude_total_timeout_s: float = Field(default=90.0, ge=10.0, le=300.0)
    # live trading needs this AND the LIVE_TRADING_ARMED environment variable AND a per-user acknowledgement
    allow_live: bool = False

    @field_validator("enabled_pairs")
    @classmethod
    def _pairs(cls, v: list[str]) -> list[str]:
        out = []
        for p in v:
            p = p.strip().upper()
            if len(p.split("_")) != 2 or not all(x.isalpha() and len(x) == 3 for x in p.split("_")):
                raise ValueError(f"bad instrument {p!r} (expected like EUR_USD)")
            if p not in out:
                out.append(p)
        return out

    @model_validator(mode="after")
    def _daily_below_weekly(self) -> "SystemSettings":
        if self.daily_loss_pct_cap >= self.weekly_loss_pct_cap:
            raise ValueError("daily loss cap must be lower than the weekly loss cap")
        return self


class UserSettings(BaseModel):
    """A user's own (tighter) limits. None = use the system cap."""

    model_config = ConfigDict(extra="forbid")

    risk_pct: float | None = Field(default=None, ge=0.01)
    daily_loss_pct: float | None = Field(default=None, ge=0.1)
    weekly_loss_pct: float | None = Field(default=None, ge=0.1)
    max_open_positions: int | None = Field(default=None, ge=1)
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)

    def violations(self, system: SystemSettings) -> list[str]:
        """Human-readable reasons these values would exceed the system caps."""
        out = []
        if self.risk_pct is not None and self.risk_pct > system.risk_pct_cap:
            out.append(f"risk per trade can be at most {system.risk_pct_cap}%")
        if self.daily_loss_pct is not None and self.daily_loss_pct > system.daily_loss_pct_cap:
            out.append(f"daily loss limit can be at most {system.daily_loss_pct_cap}%")
        if self.weekly_loss_pct is not None and self.weekly_loss_pct > system.weekly_loss_pct_cap:
            out.append(f"weekly loss limit can be at most {system.weekly_loss_pct_cap}%")
        if self.max_open_positions is not None and self.max_open_positions > system.max_open_positions_cap:
            out.append(f"open positions can be at most {system.max_open_positions_cap}")
        if self.min_confidence is not None and self.min_confidence < system.min_confidence_floor:
            out.append(f"minimum confidence can't be lower than {system.min_confidence_floor}")
        d = self.daily_loss_pct if self.daily_loss_pct is not None else system.daily_loss_pct_cap
        w = self.weekly_loss_pct if self.weekly_loss_pct is not None else system.weekly_loss_pct_cap
        if d >= w:
            out.append("daily loss limit must be lower than the weekly limit")
        return out


def effective_limits(system: SystemSettings, user: UserSettings | None = None) -> RiskLimits:
    """Combine caps and user choices; the result can never be looser than the caps."""
    user = user or UserSettings()
    risk = min(user.risk_pct if user.risk_pct is not None else system.risk_pct_cap, system.risk_pct_cap)
    daily = min(user.daily_loss_pct if user.daily_loss_pct is not None else system.daily_loss_pct_cap, system.daily_loss_pct_cap)
    weekly = min(user.weekly_loss_pct if user.weekly_loss_pct is not None else system.weekly_loss_pct_cap, system.weekly_loss_pct_cap)
    if daily >= weekly:  # keep the ordering the lock logic assumes
        daily = min(daily, weekly * 0.5)
    positions = min(user.max_open_positions if user.max_open_positions is not None else system.max_open_positions_cap, system.max_open_positions_cap)
    confidence = max(user.min_confidence if user.min_confidence is not None else system.min_confidence_floor, system.min_confidence_floor)
    return RiskLimits(
        min_confidence=confidence,
        max_risk_pct=risk,
        max_open_positions=positions,
        max_daily_loss_pct=daily,
        max_weekly_loss_pct=weekly,
        max_data_age_seconds=system.max_data_age_seconds,
        news_blackout_minutes=system.news_blackout_minutes,
    )
