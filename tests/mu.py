"""Shared builders for multi-user tests."""

from __future__ import annotations

from datetime import datetime, timezone

from accounts.repo import AccountsRepo
from accounts.security import TokenVault, hash_password
from agent.claude_client import ProposalResult
from agent.schemas import TradeProposal
from config import load_pairs
from core.orchestrator import NullNotifier, Orchestrator
from storage.db import Database
from tests.fakes import FakeBroker

NOW = datetime(2025, 3, 5, 10, 0, tzinfo=timezone.utc)  # Wednesday, inside the session


class FakeClaude:
    def __init__(self, action: str = "OPEN_LONG", confidence: float = 0.8) -> None:
        self.action, self.confidence, self.calls = action, confidence, 0
        self.seen_tools: list[str] = []

    async def propose_trade(self, snapshot, executor):
        self.calls += 1
        self.seen_tools = [t["name"] for t in executor.tool_defs()] if hasattr(executor, "tool_defs") else []
        p = TradeProposal(action=self.action, instrument=snapshot.instrument, confidence=self.confidence, thesis="Trend up. Pullback held.", invalidation="Close below the 50 EMA")
        return ProposalResult(p, True, {"kind": "proposal", "instrument": snapshot.instrument, "model": "fake", "prompt_hash": "h", "inputs": {}, "tool_calls": [], "decision": p.model_dump(mode="json"), "error": None})

    async def format_alert(self, kind, data):
        return f"{kind}: {data}"

    async def summarize_status(self, *a, **k):
        return "status"

    async def chat(self, *a, **k):
        return "reply"


async def build(path: str, n_users: int = 2, claude: FakeClaude | None = None, live_armed: bool = False, equities: list[float] | None = None):
    db = Database(path)
    await db.connect()
    repo = AccountsRepo(path)
    vault = TokenVault(TokenVault.generate_key())
    brokers: dict[str, FakeBroker] = {}
    users = []
    for i in range(n_users):
        uid = repo.create_user(f"u{i}@x.com", f"U{i}", "user", None, None, password_hash=hash_password("correct horse battery"), status="active")
        tok = f"token-{i}-" + "x" * 20
        brokers[tok] = FakeBroker(NOW, equity=(equities or [10_000.0] * n_users)[i])
        repo.upsert_broker(uid, "practice", f"101-001-{1000 + i}-001", vault.encrypt(tok), "USD")
        users.append(uid)
    market = FakeBroker(NOW)

    def factory(broker, env, acct, tok, on_secret=None):
        if tok.startswith("bad"):
            raise RuntimeError("401 unauthorized")
        return brokers.setdefault(tok, FakeBroker(NOW))

    claude = claude or FakeClaude()
    orch = Orchestrator(db=db, repo=repo, vault=vault, claude=claude, market_broker=market, all_pairs=load_pairs(), broker_factory=factory,
                        notifier=NullNotifier(), live_armed=live_armed, clock=lambda: NOW)
    orch.test_brokers = brokers
    await orch.start()
    by_user = {uid: brokers[f"token-{i}-" + "x" * 20] for i, uid in enumerate(users)}
    return orch, repo, db, claude, users, by_user, vault
