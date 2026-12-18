"""Claude orchestration: tool loop, prompt caching, structured output, retry/backoff.

Safety rules implemented here
* A trade proposal only exists if Claude calls `submit_trade_proposal` and the arguments
  validate against `TradeProposal`. Any failure (API error, timeout, invalid JSON, no
  submission, wrong instrument) is converted into a HOLD and recorded in the audit dict.
* Claude only ever sees read-only tools. Chat uses the same read-only tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from agent.prompts import ALERT_PROMPT, CHAT_SYSTEM_PROMPT, SUMMARY_PROMPT, SYSTEM_PROMPT, build_user_prompt
from agent.schemas import MarketSnapshot, TradeProposal
from agent.tools import SUBMIT_TOOL_NAME, ToolExecutor, chat_tools, proposal_tools

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
LLM_ALERT_KINDS = {"TRADE_OPENED", "TRADE_CLOSED", "STOP_ADJUSTED"}
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


class ProposalError(Exception):
    pass


@dataclass
class ProposalResult:
    proposal: TradeProposal
    ok: bool
    audit: dict = field(default_factory=dict)


@dataclass
class ChatResult:
    text: str
    ok: bool
    audit: dict = field(default_factory=dict)


def _block_to_dict(block: Any) -> dict:
    if isinstance(block, dict):
        return block
    btype = getattr(block, "type", None)
    if btype == "text":
        return {"type": "text", "text": getattr(block, "text", "")}
    if btype == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return {"type": str(btype)}


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status is not None:
        return status in RETRYABLE_STATUS
    name = type(exc).__name__
    return "Timeout" in name or "Connection" in name


def _numbers_grounded(text: str, data_json: str) -> bool:
    """True if every number in `text` also appears (numerically) in the source data."""
    allowed = {float(x) for x in _NUM.findall(data_json)}
    return all(any(abs(float(tok) - a) < 1e-9 for a in allowed) for tok in _NUM.findall(text))


def plain_alert(kind: str, data: dict) -> str:
    """Deterministic alert text. Used for safety-critical events and as the LLM fallback."""
    d = data
    if kind == "TRADE_OPENED":
        return (
            f"OPENED {d.get('side')} {d.get('instrument')} {d.get('units')} units @ {d.get('entry')} | "
            f"SL {d.get('stop_loss')} TP {d.get('take_profit')} | risk {d.get('risk_pct')}% | conf {d.get('confidence')}\n{d.get('thesis', '')}"
        ).strip()
    if kind == "TRADE_CLOSED":
        return f"CLOSED {d.get('instrument')} trade {d.get('trade_id')} @ {d.get('price')} | PnL {d.get('pnl')} | {d.get('reason', '')}".strip()
    if kind == "STOP_ADJUSTED":
        return f"STOP MOVED {d.get('instrument')} trade {d.get('trade_id')} to {d.get('new_stop')}"
    return f"{kind}: " + ", ".join(f"{k}={v}" for k, v in d.items())


class ClaudeClient:
    def __init__(
        self,
        api_key: str | None = None,
        client: Any | None = None,
        model_analysis: str = "claude-sonnet-5-5",
        model_light: str = "claude-haiku-5-5",
        total_timeout_s: float = 90.0,
        request_timeout_s: float = 60.0,
        max_attempts: int = 3,
        max_turns: int = 6,
        max_tokens: int = 1500,
        base_delay: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if client is None:
            import anthropic  # lazy import so tests don't need the SDK

            client = anthropic.AsyncAnthropic(api_key=api_key, timeout=request_timeout_s, max_retries=0)
        self.client = client
        self.model_analysis = model_analysis
        self.model_light = model_light
        self.total_timeout_s = total_timeout_s
        self.max_attempts = max_attempts
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.base_delay = base_delay
        self._sleep = sleep

    # ------------------------------------------------------------------ low level
    @staticmethod
    def _system(prompt: str) -> list[dict]:
        return [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}]

    async def _create(self, **kwargs: Any) -> Any:
        for attempt in range(self.max_attempts):
            try:
                return await self.client.messages.create(**kwargs)
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 >= self.max_attempts or not _is_retryable(exc):
                    raise
                delay = min(30.0, self.base_delay * 2**attempt) + random.uniform(0, self.base_delay / 2)
                log.warning("Claude API error %r; retry %d in %.1fs", exc, attempt + 1, delay)
                await self._sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _add_usage(audit: dict, resp: Any) -> None:
        usage = getattr(resp, "usage", None)
        if usage is None:
            return
        totals = audit.setdefault("usage", {})
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            val = getattr(usage, key, None)
            if isinstance(val, int):
                totals[key] = totals.get(key, 0) + val

    async def _run_loop(
        self,
        *,
        model: str,
        system_prompt: str,
        tools: list[dict],
        messages: list[dict],
        executor: ToolExecutor,
        audit: dict,
        submit_tool: str | None,
    ) -> tuple[dict | None, str]:
        """Drive the tool loop. Returns (submitted tool input or None, last assistant text)."""
        for _ in range(self.max_turns):
            resp = await self._create(
                model=model,
                max_tokens=self.max_tokens,
                system=self._system(system_prompt),
                tools=tools,
                messages=messages,
                tool_choice={"type": "auto"},
            )
            self._add_usage(audit, resp)
            blocks = [_block_to_dict(b) for b in resp.content]
            tool_uses = [b for b in blocks if b["type"] == "tool_use"]
            text = "".join(b.get("text", "") for b in blocks if b["type"] == "text")

            if submit_tool:
                submitted = next((b for b in tool_uses if b["name"] == submit_tool), None)
                if submitted is not None:
                    return submitted["input"], text
            if not tool_uses:
                return None, text

            messages.append({"role": "assistant", "content": blocks})
            results = []
            for tu in tool_uses:
                out = await executor.execute(tu["name"], tu["input"])
                audit["tool_calls"].append({"name": tu["name"], "input": tu["input"], "ok": "error" not in out})
                item = {"type": "tool_result", "tool_use_id": tu["id"], "content": executor.dumps(out)}
                if "error" in out:
                    item["is_error"] = True
                results.append(item)
            messages.append({"role": "user", "content": results})
        raise ProposalError(f"no final answer after {self.max_turns} turns")

    # ------------------------------------------------------------------ trade proposals
    async def propose_trade(self, snapshot: MarketSnapshot, executor: ToolExecutor) -> ProposalResult:
        instrument = snapshot.instrument
        tools = proposal_tools()
        user_prompt = build_user_prompt(json.dumps(snapshot.model_dump(mode="json"), separators=(",", ":")), instrument)
        audit: dict = {
            "kind": "proposal",
            "instrument": instrument,
            "model": self.model_analysis,
            "prompt_hash": hashlib.sha256((SYSTEM_PROMPT + json.dumps(tools, sort_keys=True) + user_prompt).encode()).hexdigest(),
            "inputs": snapshot.model_dump(mode="json"),
            "tool_calls": [],
            "error": None,
        }
        try:
            submitted, _ = await asyncio.wait_for(
                self._run_loop(
                    model=self.model_analysis,
                    system_prompt=SYSTEM_PROMPT,
                    tools=tools,
                    messages=[{"role": "user", "content": user_prompt}],
                    executor=executor,
                    audit=audit,
                    submit_tool=SUBMIT_TOOL_NAME,
                ),
                timeout=self.total_timeout_s,
            )
            if submitted is None:
                raise ProposalError("model finished without calling submit_trade_proposal")
            proposal = TradeProposal.model_validate(submitted)
            if proposal.instrument != instrument:
                raise ProposalError(f"proposal is for {proposal.instrument}, asked about {instrument}")
            audit["decision"] = proposal.model_dump()
            return ProposalResult(proposal, True, audit)
        except asyncio.TimeoutError:
            error = f"timed out after {self.total_timeout_s:.0f}s"
        except ValidationError as exc:
            error = f"invalid proposal ({exc.error_count()} validation errors)"
        except ProposalError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - anything else must also fail safe
            error = f"{type(exc).__name__}: {exc}"
        log.error("Claude proposal for %s failed, defaulting to HOLD: %s", instrument, error)
        hold = TradeProposal.hold(instrument, error)
        audit["error"] = error
        audit["decision"] = hold.model_dump()
        return ProposalResult(hold, False, audit)

    # ------------------------------------------------------------------ chat
    _SIMPLE = ("status", "balance", "equity", "pnl", "p&l", "positions", "open trades", "how are we", "how did we")
    _COMPLEX = ("why", "explain", "should", "analy", "reason", "what if", "compare", "strategy")

    def _pick_chat_model(self, text: str) -> str:
        t = text.lower()
        if len(t) < 80 and any(k in t for k in self._SIMPLE) and not any(k in t for k in self._COMPLEX):
            return self.model_light
        return self.model_analysis

    @staticmethod
    def _sanitize_history(history: list[dict]) -> list[dict]:
        """The API needs alternating roles starting with 'user'."""
        out: list[dict] = []
        for m in history:
            role, content = m.get("role"), (m.get("content") or "").strip()
            if role not in ("user", "assistant") or not content:
                continue
            if out and out[-1]["role"] == role:
                out[-1]["content"] += "\n" + content
            else:
                out.append({"role": role, "content": content})
        while out and out[0]["role"] != "user":
            out.pop(0)
        if out and out[-1]["role"] == "user":
            out.pop()  # the new user message is appended by the caller
        return out

    async def chat(self, user_text: str, history: list[dict], executor: ToolExecutor) -> ChatResult:
        model = self._pick_chat_model(user_text)
        messages = [*self._sanitize_history(history), {"role": "user", "content": user_text}]
        audit: dict = {"kind": "chat", "instrument": None, "model": model, "prompt_hash": hashlib.sha256((CHAT_SYSTEM_PROMPT + user_text).encode()).hexdigest(), "inputs": {"text": user_text}, "tool_calls": [], "error": None}
        try:
            _, text = await asyncio.wait_for(
                self._run_loop(
                    model=model,
                    system_prompt=CHAT_SYSTEM_PROMPT,
                    tools=chat_tools(),
                    messages=messages,
                    executor=executor,
                    audit=audit,
                    submit_tool=None,
                ),
                timeout=self.total_timeout_s,
            )
            text = text.strip() or "I don't have an answer for that."
            audit["decision"] = {"reply": text}
            return ChatResult(text, True, audit)
        except Exception as exc:  # noqa: BLE001
            audit["error"] = f"{type(exc).__name__}: {exc}"
            log.error("chat failed: %s", audit["error"])
            return ChatResult("Sorry, I couldn't reach Claude just now. /status and the other commands still work.", False, audit)

    # ------------------------------------------------------------------ light-weight formatting (Haiku)
    async def _light_text(self, prompt: str, data: dict, max_tokens: int = 300) -> str | None:
        data_json = json.dumps(data, default=str)
        try:
            resp = await asyncio.wait_for(
                self._create(model=self.model_light, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt + data_json}]),
                timeout=20.0,
            )
            text = "".join(b.get("text", "") for b in (_block_to_dict(b) for b in resp.content) if b["type"] == "text").strip()
        except Exception:  # noqa: BLE001
            log.warning("light model call failed", exc_info=True)
            return None
        if not text or not _numbers_grounded(text, data_json):
            log.warning("light model output rejected (empty or contains numbers not in the data)")
            return None
        return text

    async def format_alert(self, kind: str, data: dict) -> str:
        """Safety-critical alerts (locks, kill, errors) are always plain templates, never LLM text."""
        if kind in LLM_ALERT_KINDS:
            text = await self._light_text(ALERT_PROMPT, {"event": kind, **data})
            if text:
                return text
        return plain_alert(kind, data)

    async def summarize_status(self, data: dict) -> str:
        text = await self._light_text(SUMMARY_PROMPT, data, max_tokens=500)
        if text:
            return text
        return "Daily summary: " + ", ".join(f"{k}={v}" for k, v in data.items())
