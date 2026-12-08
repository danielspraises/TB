from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .backtest import BacktestConfig
from .bot import BotConfig
from .regime import AutoParams
from .risk import RiskConfig
from .strategy import TrendBreakout, TrendBreakoutParams


class ConfigError(ValueError):
    """Raised with a plain-language message when settings are invalid."""


@dataclass
class Settings:
    bot: BotConfig
    strategy: TrendBreakoutParams
    risk: RiskConfig
    backtest: BacktestConfig
    auto: AutoParams
    mode: str  # "auto" or "manual"
    magic: int
    allow_live: bool

    def build_strategy(self, mode: Optional[str] = None) -> TrendBreakout:
        mode = mode or self.mode
        return TrendBreakout(self.strategy, self.auto if mode == "auto" else None)


def _section(cls, data: dict, name: str):
    try:
        return cls(**data)
    except TypeError as exc:
        raise ConfigError(f"Unknown or misspelled setting in [{name}]: {exc}") from exc


def _validate(s: Settings) -> None:
    r = s.risk
    if s.mode not in ("auto", "manual"):
        raise ConfigError('mode must be "auto" or "manual"')
    if not 0 < r.risk_per_trade <= 0.02:
        raise ConfigError("risk_per_trade must be between 0 and 0.02 (2%)")
    if not 0 < r.max_drawdown <= 0.30:
        raise ConfigError("max_drawdown must be between 0 and 0.30 (30%)")
    if r.daily_loss_limit > r.max_drawdown:
        raise ConfigError("daily_loss_limit should not exceed max_drawdown")
    if r.max_open_risk < r.risk_per_trade:
        raise ConfigError("max_open_risk must be at least risk_per_trade")
    if s.auto.adx_range >= s.auto.adx_trend:
        raise ConfigError("[auto] adx_range must be lower than adx_trend")
    if not s.bot.symbols:
        raise ConfigError("symbols must list at least one pair")
    if s.bot.timeframe not in ("M15", "M30", "H1", "H4", "D1"):
        raise ConfigError("timeframe must be one of M15, M30, H1, H4, D1")


def load_settings(path: str | Path = "config.toml") -> Settings:
    try:
        data = tomllib.loads(Path(path).read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid: {exc}") from exc

    b = dict(data.get("bot", {}))
    magic = b.pop("magic", 26120201)
    allow_live = b.pop("allow_live", False)
    mode = b.pop("mode", "auto")

    settings = Settings(
        bot=_section(BotConfig, {"symbols": ["EURUSD"], **b}, "bot"),
        strategy=_section(TrendBreakoutParams, data.get("strategy", {}), "strategy"),
        risk=_section(RiskConfig, data.get("risk", {}), "risk"),
        backtest=_section(BacktestConfig, data.get("backtest", {}), "backtest"),
        auto=_section(AutoParams, data.get("auto", {}), "auto"),
        mode=mode,
        magic=magic,
        allow_live=allow_live,
    )
    _validate(settings)
    return settings
