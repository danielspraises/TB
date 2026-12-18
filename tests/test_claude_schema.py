import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agent.claude_client import ClaudeClient, _numbers_grounded, plain_alert
from agent.schemas import RiskVerdict, TradeProposal
from agent.tools import READ_ONLY_TOOLS, SUBMIT_TOOL_NAME, JsonFeedCalendar, StubCalendar, ToolExecutor, chat_tools, proposal_tools
from engine.market_context import build_snapshot
from engine.risk_gate import PairSpec
from storage.db import Database
from tests.fakes import FakeBroker, FakeHttpResponse

NOW = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)
EURUSD = PairSpec("EUR_USD", 0.0001, 1.5, 5)

GOOD = dict(
    action="OPEN_LONG",
    instrument="EUR_USD",
    confidence=0.78,
    stop_loss_atr_mult=1.5,
    take_profit_rr=2.0,
    thesis="H1 ADX 31 and EMA20 above EMA50 with H4 bullish. RSI recovered above 45.",
    invalidation="H1 close below 1.0850.",
)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ schema
def test_valid_proposal_round_trips():
    p = TradeProposal.model_validate(GOOD)
    assert p.is_entry and p.action == "OPEN_LONG"
    assert TradeProposal.model_validate_json(p.model_dump_json()) == p


@pytest.mark.parametrize(
    "patch",
    [
        {"action": "BUY"},
        {"action": "hold"},
        {"confidence": 1.01},
        {"confidence": -0.1},
        {"stop_loss_atr_mult": 0},
        {"stop_loss_atr_mult": -1.5},
        {"take_profit_rr": 0},
        {"thesis": "One. Two. Three."},
        {"thesis": ""},
        {"thesis": "x" * 501},
        {"instrument": ""},
        {"extra_field": 1},
    ],
)
def test_invalid_proposals_are_rejected(patch):
    with pytest.raises(ValidationError):
        TradeProposal.model_validate({**GOOD, **patch})


def test_missing_fields_rejected():
    bad = dict(GOOD)
    del bad["invalidation"]
    with pytest.raises(ValidationError):
        TradeProposal.model_validate(bad)


def test_thesis_decimals_do_not_count_as_sentences():
    TradeProposal.model_validate({**GOOD, "thesis": "Price 1.0850 held the 1.0820 level. ATR is 0.0012 on H1."})


def test_json_schema_exposes_strict_action_enum():
    schema = TradeProposal.model_json_schema()
    assert set(schema["properties"]["action"]["enum"]) == {"HOLD", "OPEN_LONG", "OPEN_SHORT", "ADJUST_STOP", "CLOSE"}
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) >= {"action", "instrument", "confidence", "thesis", "invalidation"}


def test_hold_factory_is_valid_and_zero_confidence():
    h = TradeProposal.hold("EUR_USD", "API\ntimed   out " + "x" * 400)
    assert h.action == "HOLD" and h.confidence == 0.0 and len(h.thesis) <= 500 and not h.is_entry


def test_risk_verdict_defaults():
    v = RiskVerdict(approved=False, action="HOLD", instrument="EUR_USD")
    assert v.units == 0 and v.trigger is None and v.reasons == []


def test_tool_lists_are_read_only_and_cache_marked():
    names = {t["name"] for t in READ_ONLY_TOOLS}
    assert names == {"get_pair_snapshot", "get_open_positions", "get_recent_trade_journal", "get_account_summary", "get_economic_events"}
    assert not any(n.startswith(("place", "close", "modify", "open")) for n in names)
    assert SUBMIT_TOOL_NAME not in {t["name"] for t in chat_tools()}  # chat can't submit trade proposals
    assert proposal_tools()[-1]["name"] == SUBMIT_TOOL_NAME
    for tools in (proposal_tools(), chat_tools()):
        assert tools[-1]["cache_control"] == {"type": "ephemeral"}
        assert all("cache_control" not in t for t in tools[:-1])
    assert all("cache_control" not in t for t in READ_ONLY_TOOLS)  # originals untouched


# ------------------------------------------------------------------ fake Anthropic client
def tool_use(name, input_, id_="tu_1"):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


def text(t):
    return SimpleNamespace(type="text", text=t)


def response(*blocks, usage=None):
    return SimpleNamespace(content=list(blocks), usage=usage or SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class StatusError(Exception):
    def __init__(self, status_code):
        super().__init__(f"status {status_code}")
        self.status_code = status_code


class FakeAnthropic:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict] = []
        self.messages = self  # client.messages.create(...)

    async def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item()
        return item


async def fixtures():
    broker = FakeBroker(NOW)
    db = Database(":memory:")
    await db.connect()
    executor = ToolExecutor(broker, db, {"EUR_USD": EURUSD})
    snapshot = await build_snapshot(broker, EURUSD, NOW)
    return broker, db, executor, snapshot


def client_with(script, **kw):
    async def nosleep(_):
        return None

    fake = FakeAnthropic(script)
    return ClaudeClient(client=fake, sleep=nosleep, **kw), fake


def test_valid_submission_returns_proposal_with_audit_and_caching():
    async def go():
        _, _, executor, snap = await fixtures()
        cc, fake = client_with([response(tool_use(SUBMIT_TOOL_NAME, GOOD))])
        res = await cc.propose_trade(snap, executor)
        assert res.ok and res.proposal.action == "OPEN_LONG"
        assert res.audit["prompt_hash"] and res.audit["model"] == "claude-sonnet-5-5"
        assert res.audit["usage"]["input_tokens"] == 100
        call = fake.calls[0]
        assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert call["tools"][-1]["cache_control"] == {"type": "ephemeral"}
        assert call["model"] == "claude-sonnet-5-5"
        assert '"EUR_USD"' in call["messages"][0]["content"] and "ema_200" in call["messages"][0]["content"]

    run(go())


def test_tool_loop_executes_read_only_tools_then_submits():
    async def go():
        broker, _, executor, snap = await fixtures()
        cc, fake = client_with(
            [
                response(text("checking"), tool_use("get_open_positions", {}, "a"), tool_use("get_pair_snapshot", {"instrument": "EUR_USD", "timeframe": "H4"}, "b")),
                response(tool_use("get_economic_events", {"currency": "USD", "hours_ahead": 4}, "c")),
                response(tool_use(SUBMIT_TOOL_NAME, {**GOOD, "action": "HOLD", "confidence": 0.4})),
            ]
        )
        res = await cc.propose_trade(snap, executor)
        assert res.ok and res.proposal.action == "HOLD"
        assert [t["name"] for t in res.audit["tool_calls"]] == ["get_open_positions", "get_pair_snapshot", "get_economic_events"]
        assert all(t["ok"] for t in res.audit["tool_calls"])
        # the second request carried the assistant tool_use blocks and our tool_result blocks
        second = fake.calls[1]["messages"]
        assert second[1]["role"] == "assistant" and second[2]["role"] == "user"
        results = second[2]["content"]
        assert {r["tool_use_id"] for r in results} == {"a", "b"}
        snapshot_result = json.loads(next(r for r in results if r["tool_use_id"] == "b")["content"])
        assert snapshot_result["timeframe"] == "H4" and "atr_14" in snapshot_result
        assert broker.orders == []  # tools cannot trade

    run(go())


@pytest.mark.parametrize(
    "script",
    [
        [response(tool_use(SUBMIT_TOOL_NAME, {**GOOD, "action": "BUY_NOW"}))],  # invalid enum
        [response(tool_use(SUBMIT_TOOL_NAME, {**GOOD, "confidence": 7}))],  # out of range
        [response(tool_use(SUBMIT_TOOL_NAME, {"garbage": True}))],  # wrong shape
        [response(tool_use(SUBMIT_TOOL_NAME, "not a dict"))],  # not even an object
        [response(text("I think we should buy EUR_USD."))],  # prose instead of the tool
        [response(tool_use(SUBMIT_TOOL_NAME, {**GOOD, "instrument": "GBP_USD"}))],  # wrong pair
        [RuntimeError("network down")],
        [StatusError(400)],  # non-retryable API error
        [response(tool_use("get_open_positions", {}, str(i))) for i in range(6)],  # never submits
    ],
)
def test_any_failure_defaults_to_hold(script):
    async def go():
        _, _, executor, snap = await fixtures()
        cc, _ = client_with(script)
        res = await cc.propose_trade(snap, executor)
        assert not res.ok and res.proposal.action == "HOLD" and res.proposal.instrument == "EUR_USD"
        assert res.audit["error"] and res.audit["decision"]["action"] == "HOLD"

    run(go())


def test_timeout_defaults_to_hold():
    async def go():
        _, _, executor, snap = await fixtures()

        async def slow():
            await asyncio.sleep(5)

        cc, _ = client_with([slow], total_timeout_s=0.05)
        res = await cc.propose_trade(snap, executor)
        assert not res.ok and res.proposal.action == "HOLD" and "timed out" in res.audit["error"]

    run(go())


def test_retries_transient_errors_then_succeeds_and_gives_up_on_persistent():
    async def go():
        _, _, executor, snap = await fixtures()
        cc, fake = client_with([StatusError(529), StatusError(429), response(tool_use(SUBMIT_TOOL_NAME, GOOD))])
        assert (await cc.propose_trade(snap, executor)).ok
        assert len(fake.calls) == 3

        cc, fake = client_with([StatusError(503)] * 3)
        res = await cc.propose_trade(snap, executor)
        assert not res.ok and len(fake.calls) == 3 and res.proposal.action == "HOLD"

    run(go())


def test_executor_rejects_unknown_tools_and_disallowed_instruments():
    async def go():
        _, _, executor, _ = await fixtures()
        assert "error" in await executor.execute("place_market_order", {"instrument": "EUR_USD", "units": 1})
        assert "error" in await executor.execute("close_all_trades", {})
        r = await executor.execute("get_pair_snapshot", {"instrument": "XAU_USD", "timeframe": "H1"})
        assert "not allowed" in r["error"]
        assert "error" in await executor.execute("get_pair_snapshot", {"instrument": "EUR_USD", "timeframe": "D"})
        assert "error" in await executor.execute("get_recent_trade_journal", {"bogus": 1})
        acct = await executor.execute("get_account_summary", {})
        assert acct["equity"] == 10_000.0

    run(go())


# ------------------------------------------------------------------ chat & light model
def test_chat_uses_read_only_tools_and_picks_models():
    async def go():
        _, db, executor, _ = await fixtures()
        cc, fake = client_with(
            [
                response(tool_use("get_recent_trade_journal", {"limit": 3}, "j")),
                response(text("Last trade was a long EUR/USD.")),
                response(text("Balance is 10,000.")),
            ]
        )
        r = await cc.chat("Why did you enter EUR/USD?", [{"role": "assistant", "content": "stale"}, {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}], executor)
        assert r.ok and "long EUR/USD" in r.text
        first = fake.calls[0]
        assert first["model"] == "claude-sonnet-5-5"
        assert SUBMIT_TOOL_NAME not in {t["name"] for t in first["tools"]}
        assert [m["role"] for m in first["messages"]] == ["user", "assistant", "user"]  # leading assistant dropped
        r2 = await cc.chat("what's my balance?", [], executor)
        assert fake.calls[2]["model"] == "claude-haiku-5-5" and r2.text.startswith("Balance")

    run(go())


def test_chat_failure_returns_friendly_message():
    async def go():
        _, _, executor, _ = await fixtures()
        cc, _ = client_with([RuntimeError("x")])
        r = await cc.chat("hello", [], executor)
        assert not r.ok and "couldn't reach Claude" in r.text

    run(go())


def test_alert_numbers_must_be_grounded_else_template_fallback():
    assert _numbers_grounded("Opened EUR_USD 1000 units at 1.1001", json.dumps({"units": 1000, "entry": 1.1001}))
    assert _numbers_grounded("at 1.10010", json.dumps({"entry": 1.1001}))
    assert not _numbers_grounded("Opened with 5000 units", json.dumps({"units": 1000}))

    async def go():
        data = {"side": "LONG", "instrument": "EUR_USD", "units": 1000, "entry": 1.1001, "stop_loss": 1.0986, "take_profit": 1.1031, "risk_pct": 0.5, "confidence": 0.8, "thesis": "ok"}
        cc, fake = client_with([response(text("🟢 Opened LONG EUR_USD, 1000 units at 1.1001"))])
        assert (await cc.format_alert("TRADE_OPENED", data)).startswith("🟢")
        assert fake.calls[0]["model"] == "claude-haiku-5-5"
        cc, _ = client_with([response(text("🟢 Opened 9999 units, sure win"))])  # invented number
        assert (await cc.format_alert("TRADE_OPENED", data)) == plain_alert("TRADE_OPENED", data)
        cc, fake = client_with([])  # safety alerts never touch the LLM
        out = await cc.format_alert("KILL", {"reason": "weekly loss 5.1%"})
        assert "KILL" in out and fake.calls == []
        cc, _ = client_with([RuntimeError("down")])
        assert "OPENED LONG" in await cc.format_alert("TRADE_OPENED", data)

    run(go())


# ------------------------------------------------------------------ calendar
def test_stub_and_json_feed_calendar():
    class FeedClient:
        async def get(self, url):
            return FakeHttpResponse(
                200,
                [
                    {"title": "NFP", "country": "USD", "date": "2025-03-05T11:30:00+00:00", "impact": "High"},
                    {"title": "CPI", "country": "EUR", "date": "2025-03-05T12:00:00Z", "impact": "Medium"},
                    {"title": "Far", "country": "USD", "date": "2025-03-07T12:00:00Z", "impact": "High"},
                    {"title": "Other", "country": "JPY", "date": "2025-03-05T11:00:00Z", "impact": "High"},
                    {"nonsense": True},
                ],
            )

    async def go():
        assert await StubCalendar().upcoming(["USD"], 4) == []
        cal = JsonFeedCalendar("http://x", client=FeedClient())
        events = await cal.upcoming(["USD", "EUR"], 4, now=NOW)
        assert [(e.title, e.impact) for e in events] == [("NFP", "high"), ("CPI", "medium")]

        class Broken:
            async def get(self, url):
                raise RuntimeError("dns")

        assert await JsonFeedCalendar("http://x", client=Broken()).upcoming(["USD"], 4, now=NOW) == []

    run(go())
