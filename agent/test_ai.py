"""Free stand-in for Claude, for testing the whole pipeline without paying for API calls.

Never used for real-money accounts (the orchestrator refuses live trading unless ai_mode is "claude").
Proposals still go through the real risk gate, sizing, bracket orders and per-user locks.
"""

from __future__ import annotations

import json
from typing import Literal

from agent.claude_client import ChatResult, ProposalResult, plain_alert
from agent.schemas import MarketSnapshot, TradeProposal

TestBehavior = Literal["hold", "rules"]


def rule_based_proposal(s: MarketSnapshot) -> TradeProposal:
    """A deliberately plain trend-follow rule. Not a trading edge: it exists to exercise the pipeline."""
    h1, h4 = s.primary, s.timeframes.get("H4")
    hold = lambda why: TradeProposal(action="HOLD", instrument=s.instrument, confidence=0.0, thesis=f"Test rules: {why}.", invalidation="n/a")  # noqa: E731
    if h1 is None or None in (h1.ema_20, h1.ema_50, h1.ema_200, h1.adx_14, h1.rsi_14):
        return hold("not enough indicator data")
    up = s.htf_bias == "BULLISH" and h1.regime == "TRENDING_UP" and h1.ema_20 > h1.ema_50 > h1.ema_200 and h1.close > h1.ema_20
    down = s.htf_bias == "BEARISH" and h1.regime == "TRENDING_DOWN" and h1.ema_20 < h1.ema_50 < h1.ema_200 and h1.close < h1.ema_20
    if up and h1.adx_14 >= 20 and 45 <= h1.rsi_14 <= 70:
        side, action = "up", "OPEN_LONG"
    elif down and h1.adx_14 >= 20 and 30 <= h1.rsi_14 <= 55:
        side, action = "down", "OPEN_SHORT"
    else:
        return hold("no aligned H4/H1 trend")
    return TradeProposal(
        action=action,
        instrument=s.instrument,
        confidence=0.75,
        stop_loss_atr_mult=1.5,
        take_profit_rr=2.0,
        thesis=f"Test rules: H4 {s.htf_bias.lower()} and H1 EMAs stacked {side} with ADX {h1.adx_14:.0f}.",
        invalidation=f"H1 close back through the 50 EMA ({h1.ema_50:.5g})",
    )


class TestAI:
    __test__ = False  # not a pytest class

    def __init__(self, behavior: TestBehavior = "rules") -> None:
        self.behavior = behavior

    @property
    def label(self) -> str:
        return f"test-ai:{self.behavior}"

    async def propose_trade(self, snapshot: MarketSnapshot, executor=None) -> ProposalResult:
        if self.behavior == "hold":
            p = TradeProposal(action="HOLD", instrument=snapshot.instrument, confidence=0.0, thesis="Test mode: always HOLD.", invalidation="n/a")
        else:
            p = rule_based_proposal(snapshot)
        audit = {"kind": "proposal", "instrument": snapshot.instrument, "model": self.label, "prompt_hash": "test-ai", "inputs": snapshot.model_dump(mode="json"),
                 "tool_calls": [], "decision": p.model_dump(mode="json"), "error": None}
        return ProposalResult(p, True, audit)

    async def chat(self, user_text: str, history: list[dict], executor=None) -> ChatResult:
        text = "Test AI mode is on, so I'm not calling Claude. Use /status for your account, or ask your administrator to switch the AI mode to Claude."
        return ChatResult(text, True, {"kind": "chat", "instrument": None, "model": self.label, "prompt_hash": "test-ai", "inputs": {"text": user_text}, "tool_calls": [], "decision": None, "error": None})

    async def format_alert(self, kind: str, data: dict) -> str:
        return plain_alert(kind, data)

    async def summarize_status(self, data: dict) -> str:
        return "Daily summary: " + json.dumps(data, default=str)[:900]
