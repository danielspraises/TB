"""Pydantic models shared between the quant engine, Claude and the risk gate."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Action = Literal["HOLD", "OPEN_LONG", "OPEN_SHORT", "ADJUST_STOP", "CLOSE"]
Regime = Literal["TRENDING_UP", "TRENDING_DOWN", "RANGING", "HIGH_VOLATILITY", "LOW_LIQUIDITY"]
Bias = Literal["BULLISH", "BEARISH", "NEUTRAL"]

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


class TradeProposal(BaseModel):
    """What Claude is allowed to say. It is a *proposal*, never an order."""

    model_config = ConfigDict(extra="forbid")

    action: Action
    instrument: str = Field(min_length=3, max_length=16, description="e.g. EUR_USD")
    confidence: float = Field(ge=0.0, le=1.0)
    stop_loss_atr_mult: float = Field(default=1.5, gt=0.0, le=10.0, description="Stop distance in multiples of ATR_14")
    take_profit_rr: float = Field(default=2.0, gt=0.0, le=10.0, description="Reward-to-risk ratio")
    thesis: str = Field(max_length=500, description="At most 2 sentences, grounded in snapshot numbers")
    invalidation: str = Field(max_length=300)

    @field_validator("thesis")
    @classmethod
    def _thesis_max_two_sentences(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("thesis must not be empty")
        sentences = [s for s in _SENTENCE_SPLIT.split(v) if s]
        if len(sentences) > 2:
            raise ValueError("thesis must be at most 2 sentences")
        return v

    @classmethod
    def hold(cls, instrument: str, reason: str) -> "TradeProposal":
        """Safe default used whenever Claude fails, times out or returns garbage."""
        reason = " ".join(reason.split())[:200] or "no reason given"
        return cls(
            action="HOLD",
            instrument=instrument,
            confidence=0.0,
            stop_loss_atr_mult=1.5,
            take_profit_rr=2.0,
            thesis=f"Defaulted to HOLD: {reason}",
            invalidation="n/a",
        )

    @property
    def is_entry(self) -> bool:
        return self.action in ("OPEN_LONG", "OPEN_SHORT")

    def fingerprint(self) -> str:
        return f"{self.action}|{self.stop_loss_atr_mult:.4f}|{self.take_profit_rr:.4f}"


class TimeframeFeatures(BaseModel):
    timeframe: str
    candle_time: datetime  # open time of the last CLOSED candle used
    close: float
    ema_20: float | None
    ema_50: float | None
    ema_200: float | None
    adx_14: float | None
    rsi_14: float | None
    macd: float | None
    macd_signal: float | None
    macd_hist: float | None
    atr_14: float | None
    bb_upper: float | None
    bb_mid: float | None
    bb_lower: float | None
    swing_high: float | None
    swing_low: float | None
    dist_resistance_atr: float | None
    dist_support_atr: float | None
    regime: Regime


class MarketSnapshot(BaseModel):
    instrument: str
    as_of: datetime
    quote_time: datetime
    bid: float
    ask: float
    spread_pips: float
    regime: Regime  # from the primary (H1) timeframe
    htf_bias: Bias  # from H4
    timeframes: dict[str, TimeframeFeatures]

    @property
    def primary(self) -> TimeframeFeatures | None:
        return self.timeframes.get("H1")


class RiskCheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class RiskVerdict(BaseModel):
    approved: bool
    action: Action
    instrument: str
    reasons: list[str] = Field(default_factory=list, description="Details of failed checks")
    checks: list[RiskCheck] = Field(default_factory=list)
    side: Literal["LONG", "SHORT"] | None = None
    units: int = 0
    entry_reference_price: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    new_stop_price: float | None = None
    trade_id: str | None = None
    risk_amount: float | None = None
    risk_pct: float | None = None
    stop_distance_pips: float | None = None
    spread_pips: float | None = None
    trigger: Literal["PAUSE_DAY", "KILL"] | None = None
