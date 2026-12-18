"""Typed environment configuration (pydantic-settings)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from config import load_pairs  # noqa: F401  (re-exported for convenience)
from engine.risk_gate import RiskLimits

LIVE_ARM_PHRASE = "YES_I_UNDERSTAND"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False)

    # Anthropic
    anthropic_api_key: SecretStr
    claude_model_analysis: str = "claude-sonnet-5-5"
    claude_model_light: str = "claude-haiku-5-5"
    claude_total_timeout_s: float = Field(default=90.0, gt=0)

    # OANDA
    oanda_api_token: SecretStr
    oanda_account_id: str
    oanda_env: Literal["practice", "live"] = "practice"
    live_trading_armed: str = ""

    # Telegram
    telegram_bot_token: SecretStr
    telegram_allowed_user_id: int

    # Trading
    account_currency: str = "USD"
    analysis_timeframe: Literal["M15", "H1"] = "H1"
    min_confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    max_risk_pct: float = Field(default=0.5, gt=0.0, le=2.0)
    max_open_positions: int = Field(default=3, ge=1, le=10)
    max_daily_loss_pct: float = Field(default=2.0, gt=0.0, le=10.0)
    max_weekly_loss_pct: float = Field(default=5.0, gt=0.0, le=25.0)
    max_data_age_seconds: float = Field(default=120.0, gt=0.0)
    news_blackout_minutes: float = Field(default=30.0, ge=0.0)
    econ_calendar_url: str = ""

    # Read-only dashboard (binds to localhost unless a token is set)
    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = Field(default=8765, ge=1, le=65535)
    dashboard_token: SecretStr = SecretStr("")

    # Misc
    pairs_file: str = "config/pairs.yaml"
    database_path: str = "data/fx_agent.db"
    reconcile_interval_seconds: int = Field(default=60, ge=10)
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _live_requires_arming(self) -> "Settings":
        if self.oanda_env == "live" and self.live_trading_armed != LIVE_ARM_PHRASE:
            raise ValueError(
                f"OANDA_ENV=live requires LIVE_TRADING_ARMED={LIVE_ARM_PHRASE}. "
                "Refusing to start in live mode."
            )
        if self.dashboard_enabled and self.dashboard_host not in ("127.0.0.1", "localhost", "::1") and not self.dashboard_token.get_secret_value():
            raise ValueError("DASHBOARD_TOKEN is required when DASHBOARD_HOST is not a local address")
        if self.max_daily_loss_pct >= self.max_weekly_loss_pct:
            raise ValueError("MAX_DAILY_LOSS_PCT must be lower than MAX_WEEKLY_LOSS_PCT")
        return self

    @property
    def is_live(self) -> bool:
        return self.oanda_env == "live"

    def risk_limits(self) -> RiskLimits:
        return RiskLimits(
            min_confidence=self.min_confidence,
            max_risk_pct=self.max_risk_pct,
            max_open_positions=self.max_open_positions,
            max_daily_loss_pct=self.max_daily_loss_pct,
            max_weekly_loss_pct=self.max_weekly_loss_pct,
            max_data_age_seconds=self.max_data_age_seconds,
            news_blackout_minutes=self.news_blackout_minutes,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
