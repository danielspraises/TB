"""Read-only tools exposed to Claude, plus the economic-calendar interface.

Nothing in this module can place, modify or close a trade. `ToolExecutor` is handed
a broker only to *read* from it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from agent.schemas import TradeProposal
from brokers.base import BrokerInterface
from engine.market_context import TIMEFRAMES, build_timeframe_features
from engine.risk_gate import EconomicEvent, PairSpec
from storage.db import ControlState, Database

log = logging.getLogger(__name__)

# ----------------------------------------------------------------------------- tool schemas
READ_ONLY_TOOLS: list[dict] = [
    {
        "name": "get_pair_snapshot",
        "description": "Closed-candle indicator features, regime and structure levels for one allowed instrument on one timeframe (M15, H1 or H4).",
        "input_schema": {
            "type": "object",
            "properties": {
                "instrument": {"type": "string", "description": "e.g. EUR_USD"},
                "timeframe": {"type": "string", "enum": list(TIMEFRAMES)},
            },
            "required": ["instrument", "timeframe"],
        },
    },
    {
        "name": "get_open_positions",
        "description": "All currently open trades with units (negative = short), entry, stop loss, take profit and unrealized PnL.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_recent_trade_journal",
        "description": "Most recent trades from the journal (newest first) including thesis, invalidation, confidence and realized PnL.",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}},
        },
    },
    {
        "name": "get_account_summary",
        "description": "Balance, equity, unrealized PnL, today's and this week's PnL in percent, and the bot state (ACTIVE/PAUSED/KILLED).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_economic_events",
        "description": "Upcoming economic calendar events for a currency within the next N hours, with impact level.",
        "input_schema": {
            "type": "object",
            "properties": {
                "currency": {"type": "string", "description": "3-letter code, e.g. USD"},
                "hours_ahead": {"type": "integer", "minimum": 1, "maximum": 48, "default": 4},
            },
            "required": ["currency"],
        },
    },
]

SUBMIT_TOOL_NAME = "submit_trade_proposal"


def submit_tool_definition() -> dict:
    return {
        "name": SUBMIT_TOOL_NAME,
        "description": "Submit your final trade proposal. Call exactly once, last.",
        "input_schema": TradeProposal.model_json_schema(),
    }


def _with_cache_marker(tools: list[dict]) -> list[dict]:
    """Copy tool defs and put a cache breakpoint on the last one (caches the whole tool block)."""
    out = [dict(t) for t in tools]
    out[-1]["cache_control"] = {"type": "ephemeral"}
    return out


# The shared market analysis has no single account, so it gets no account-summary tool and sees
# only anonymised, aggregated positions and journal (see MarketToolExecutor).
MARKET_TOOLS: list[dict] = [t for t in READ_ONLY_TOOLS if t["name"] != "get_account_summary"]


def proposal_tools() -> list[dict]:
    return _with_cache_marker([*MARKET_TOOLS, submit_tool_definition()])


def chat_tools() -> list[dict]:
    return _with_cache_marker(READ_ONLY_TOOLS)


# ----------------------------------------------------------------------------- calendar
class EconomicCalendar(Protocol):
    async def upcoming(self, currencies: list[str], hours_ahead: float, now: datetime | None = None) -> list[EconomicEvent]: ...


class StubCalendar:
    """No-op calendar: returns no events. Replace with JsonFeedCalendar for real data."""

    async def upcoming(self, currencies, hours_ahead, now=None):  # noqa: D401
        return []


class JsonFeedCalendar:
    """Reads a ForexFactory-style JSON feed: [{title, country, date, impact}, ...].

    `country` is a currency code (USD, EUR...). `impact` is High/Medium/Low/Holiday.
    Any network or parsing failure returns no events (and logs): the gate's news check is then
    a no-op, so treat this feed as best-effort and keep MAX exposure limits conservative.
    """

    def __init__(self, url: str, client: Any | None = None, cache_seconds: int = 600) -> None:
        self.url = url
        self._client = client
        self._cache_seconds = cache_seconds
        self._cached: tuple[datetime, list[EconomicEvent]] | None = None

    async def _load(self, now: datetime) -> list[EconomicEvent]:
        if self._cached and (now - self._cached[0]).total_seconds() < self._cache_seconds:
            return self._cached[1]
        client = self._client
        if client is None:
            import httpx

            client = httpx.AsyncClient(timeout=10.0)
            self._client = client
        resp = await client.get(self.url)
        if resp.status_code != 200:
            raise RuntimeError(f"calendar feed returned HTTP {resp.status_code}")
        events: list[EconomicEvent] = []
        for item in resp.json():
            try:
                t = datetime.fromisoformat(str(item["date"]).replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=timezone.utc)
                events.append(
                    EconomicEvent(
                        currency=str(item.get("country") or item.get("currency")).upper(),
                        title=str(item.get("title", "")),
                        impact=str(item.get("impact", "low")).lower(),
                        time=t.astimezone(timezone.utc),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue
        self._cached = (now, events)
        return events

    async def upcoming(self, currencies, hours_ahead, now=None):
        now = now or datetime.now(timezone.utc)
        try:
            events = await self._load(now)
        except Exception:  # noqa: BLE001
            log.exception("economic calendar unavailable")
            return []
        wanted = {c.upper() for c in currencies}
        horizon = now + timedelta(hours=hours_ahead)
        return sorted(
            (e for e in events if e.currency in wanted and now - timedelta(hours=1) <= e.time <= horizon),
            key=lambda e: e.time,
        )


# ----------------------------------------------------------------------------- executor
class ToolExecutor:
    """Executes Claude's read-only tool calls. Always returns a JSON-serialisable dict."""

    def __init__(
        self,
        broker: BrokerInterface,
        db: Database,
        pairs: dict[str, PairSpec],
        calendar: EconomicCalendar | None = None,
        control: ControlState | None = None,
    ) -> None:
        self.broker, self.db, self.pairs = broker, db, pairs
        self.calendar = calendar or StubCalendar()
        self.control = control
        self._handlers = {
            "get_pair_snapshot": self._pair_snapshot,
            "get_open_positions": self._open_positions,
            "get_recent_trade_journal": self._journal,
            "get_account_summary": self._account,
            "get_economic_events": self._events,
        }

    async def execute(self, name: str, arguments: dict | None) -> dict:
        handler = self._handlers.get(name)
        if handler is None:
            return {"error": f"unknown or disallowed tool {name!r}"}
        try:
            return await handler(**(arguments or {}))
        except TypeError as exc:
            return {"error": f"bad arguments: {exc}"}
        except Exception as exc:  # noqa: BLE001 - tool failures go back to the model, not up the stack
            log.warning("tool %s failed: %r", name, exc)
            return {"error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def dumps(result: dict) -> str:
        return json.dumps(result, default=str)

    async def _pair_snapshot(self, instrument: str, timeframe: str) -> dict:
        if instrument not in self.pairs:
            return {"error": f"instrument {instrument!r} is not allowed", "allowed": sorted(self.pairs)}
        if timeframe not in TIMEFRAMES:
            return {"error": f"timeframe must be one of {list(TIMEFRAMES)}"}
        pair = self.pairs[instrument]
        quote = (await self.broker.get_pricing([instrument]))[instrument]
        feats = await build_timeframe_features(self.broker, pair, timeframe, quote.spread_pips(pair.pip_size))
        return {**feats.model_dump(mode="json"), "bid": quote.bid, "ask": quote.ask, "spread_pips": round(quote.spread_pips(pair.pip_size), 3)}

    async def _open_positions(self) -> dict:
        trades = await self.broker.get_open_trades()
        return {"count": len(trades), "positions": [{**asdict(t), "side": t.side} for t in trades]}

    async def _journal(self, limit: int = 10) -> dict:
        limit = max(1, min(int(limit), 50))
        rows = await self.db.recent_trades(limit)
        keep = ("broker_trade_id", "instrument", "side", "units", "entry_price", "stop_loss", "take_profit", "opened_at", "closed_at", "close_price", "realized_pnl", "status", "thesis", "invalidation", "confidence", "close_reason")
        return {"trades": [{k: r.get(k) for k in keep} for r in rows]}

    async def _account(self) -> dict:
        s = await self.broker.get_account_summary()
        out: dict[str, Any] = asdict(s)
        if self.control is not None:
            out["bot_state"] = self.control.label()
            for label, start in (("daily", self.control.day_start_equity), ("weekly", self.control.week_start_equity)):
                if start:
                    out[f"{label}_pnl_pct"] = round((s.equity - start) / start * 100.0, 3)
        return out

    async def _events(self, currency: str, hours_ahead: int = 4) -> dict:
        hours_ahead = max(1, min(int(hours_ahead), 48))
        events = await self.calendar.upcoming([currency], hours_ahead)
        return {"currency": currency.upper(), "hours_ahead": hours_ahead, "events": [{"title": e.title, "impact": e.impact, "time": e.time.isoformat()} for e in events]}


class MarketToolExecutor(ToolExecutor):
    """Tools for the SHARED analysis that proposes one signal per pair for every account.

    It can read market data and the economic calendar, plus anonymised aggregates of what the
    system holds. It cannot see any user's identity, balance or credentials.
    """

    def __init__(self, market_broker: BrokerInterface, db, pairs: dict[str, PairSpec], calendar: EconomicCalendar | None = None) -> None:
        super().__init__(market_broker, db, pairs, calendar, None)
        self._handlers = {
            "get_pair_snapshot": self._pair_snapshot,
            "get_open_positions": self._aggregate_positions,
            "get_recent_trade_journal": self._anonymous_journal,
            "get_economic_events": self._events,
        }

    async def _aggregate_positions(self) -> dict:
        rows = await self.db.aggregate_open_positions()
        return {"note": "aggregate across all managed accounts; no account identities", "positions": rows}

    async def _anonymous_journal(self, limit: int = 10) -> dict:
        limit = max(1, min(int(limit), 50))
        return {"trades": await self.db.recent_trades_anonymous(limit)}
