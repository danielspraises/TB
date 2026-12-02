from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .backtest import BacktestConfig
from .bot import BotConfig
from .risk import RiskConfig
from .strategy import TrendBreakoutParams


@dataclass
class Settings:
    bot: BotConfig
    strategy: TrendBreakoutParams
    risk: RiskConfig
    backtest: BacktestConfig
    magic: int
    allow_live: bool


def load_settings(path: str | Path = "config.toml") -> Settings:
    data = tomllib.loads(Path(path).read_text())
    b, s, r, bt = (data.get(k, {}) for k in ("bot", "strategy", "risk", "backtest"))

    bot = BotConfig(
        symbols=b.get("symbols", ["EURUSD"]),
        timeframe=b.get("timeframe", "H4"),
        poll_seconds=b.get("poll_seconds", 30),
        max_spread_atr=b.get("max_spread_atr", 0.15),
        dry_run=b.get("dry_run", True),
        flatten_on_halt=b.get("flatten_on_halt", True),
        max_consecutive_errors=b.get("max_consecutive_errors", 5),
    )
    return Settings(
        bot=bot,
        strategy=TrendBreakoutParams(**s),
        risk=RiskConfig(**r),
        backtest=BacktestConfig(**bt),
        magic=b.get("magic", 26120201),
        allow_live=b.get("allow_live", False),
    )
