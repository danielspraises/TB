"""Chooses, on every call, between real Claude and the free test AI.

The choice is read from the superadmin's system settings each time, so switching in the console takes
effect on the next analysis with no restart. Model names and the timeout are applied the same way.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from accounts.settings_models import SystemSettings
from agent.claude_client import ChatResult, ClaudeClient, ProposalResult, plain_alert
from agent.schemas import MarketSnapshot, TradeProposal
from agent.test_ai import TestAI

log = logging.getLogger("fx-agent.ai")


class AIRouter:
    def __init__(self, get_settings: Callable[[], SystemSettings], api_key: str = "", claude_factory: Callable[..., Any] | None = None) -> None:
        self._get_settings = get_settings
        self._api_key = api_key.strip()
        self._factory = claude_factory or (lambda **kw: ClaudeClient(api_key=self._api_key, **kw))
        self._claude: Any | None = None
        self.last_mode: str | None = None

    @property
    def key_configured(self) -> bool:
        return bool(self._api_key)

    def settings(self) -> SystemSettings:
        return self._get_settings()

    def _pick(self) -> tuple[str, Any | None]:
        """Returns (mode, backend). backend None means Claude is selected but unavailable."""
        s = self._get_settings()
        if s.ai_mode != self.last_mode:
            log.warning("AI mode is now %r", s.ai_mode)
            self.last_mode = s.ai_mode
        if s.ai_mode == "test_hold":
            return s.ai_mode, TestAI("hold")
        if s.ai_mode == "test_rules":
            return s.ai_mode, TestAI("rules")
        if not self._api_key:
            return s.ai_mode, None
        if self._claude is None:
            self._claude = self._factory(model_analysis=s.claude_model_analysis, model_light=s.claude_model_light, total_timeout_s=s.claude_total_timeout_s)
        self._claude.model_analysis, self._claude.model_light, self._claude.total_timeout_s = s.claude_model_analysis, s.claude_model_light, s.claude_total_timeout_s
        return s.ai_mode, self._claude

    async def propose_trade(self, snapshot: MarketSnapshot, executor: Any) -> ProposalResult:
        _, backend = self._pick()
        if backend is None:
            err = "Claude mode is on but ANTHROPIC_API_KEY is not set"
            hold = TradeProposal.hold(snapshot.instrument, err)
            return ProposalResult(hold, False, {"kind": "proposal", "instrument": snapshot.instrument, "model": None, "prompt_hash": None, "inputs": {}, "tool_calls": [], "decision": hold.model_dump(mode="json"), "error": err})
        return await backend.propose_trade(snapshot, executor)

    async def chat(self, text: str, history: list[dict], executor: Any) -> ChatResult:
        _, backend = self._pick()
        if backend is None:
            return ChatResult("The administrator has turned on Claude mode but no API key is configured on the server.", False, {"kind": "chat", "model": None, "inputs": {"text": text}, "tool_calls": [], "error": "no api key"})
        return await backend.chat(text, history, executor)

    async def format_alert(self, kind: str, data: dict) -> str:
        _, backend = self._pick()
        return plain_alert(kind, data) if backend is None else await backend.format_alert(kind, data)

    async def summarize_status(self, data: dict) -> str:
        _, backend = self._pick()
        return "Daily summary unavailable (no Claude API key configured)." if backend is None else await backend.summarize_status(data)
