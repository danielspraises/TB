"""Periodic reconciliation between the local trade journal and the broker.

The broker is the source of truth. Discrepancies are repaired in the local DB and
reported through `on_issue` (wired to Telegram in main.py).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from brokers.base import BrokerInterface
from storage.db import Database

log = logging.getLogger(__name__)


@dataclass
class ReconcileReport:
    adopted: list[str] = field(default_factory=list)  # open at broker, unknown locally
    closed_at_broker: list[str] = field(default_factory=list)  # open locally, gone at broker
    stop_synced: list[str] = field(default_factory=list)  # local stop differed from broker
    naked: list[str] = field(default_factory=list)  # open at broker WITHOUT a stop loss
    naked_closed: list[str] = field(default_factory=list)

    @property
    def has_issues(self) -> bool:
        return bool(self.adopted or self.closed_at_broker or self.naked)


class Reconciler:
    def __init__(
        self,
        broker: BrokerInterface,
        db: Database,
        on_issue: Callable[[str], Awaitable[None]] | None = None,
        close_naked: bool = False,
    ) -> None:
        self.broker = broker
        self.db = db
        self.on_issue = on_issue
        self.close_naked = close_naked

    async def reconcile_once(self) -> ReconcileReport:
        report = ReconcileReport()
        broker_trades = {t.trade_id: t for t in await self.broker.get_open_trades()}
        local = {r["broker_trade_id"]: r for r in await self.db.open_trades()}

        for trade_id, t in broker_trades.items():
            if trade_id not in local:
                await self.db.insert_trade(
                    {
                        "broker_trade_id": trade_id,
                        "client_order_id": t.client_id,
                        "instrument": t.instrument,
                        "side": t.side,
                        "units": abs(t.units),
                        "entry_price": t.entry_price,
                        "stop_loss": t.stop_loss,
                        "take_profit": t.take_profit,
                        "opened_at": t.open_time,
                        "source": "reconciler",
                    }
                )
                report.adopted.append(trade_id)
            elif (local[trade_id]["stop_loss"] or None) != (t.stop_loss or None):
                await self.db.update_trade_stop(trade_id, t.stop_loss)
                report.stop_synced.append(trade_id)

            if t.stop_loss is None:
                report.naked.append(trade_id)
                if self.close_naked:
                    try:
                        await self.broker.close_trade(trade_id)
                        await self.db.close_trade_record(trade_id, None, None, "naked_trade_closed_by_reconciler")
                        report.naked_closed.append(trade_id)
                    except Exception:  # noqa: BLE001
                        log.exception("could not close naked trade %s", trade_id)

        for trade_id in set(local) - set(broker_trades):
            await self.db.close_trade_record(trade_id, None, None, "closed_at_broker")
            report.closed_at_broker.append(trade_id)

        if report.has_issues and self.on_issue:
            lines = ["Reconciliation found differences:"]
            if report.adopted:
                lines.append(f"- trades open at broker but unknown locally (adopted): {report.adopted}")
            if report.closed_at_broker:
                lines.append(f"- trades closed at broker (SL/TP/manual): {report.closed_at_broker}")
            if report.naked:
                suffix = " (closed)" if report.naked_closed else " - NO STOP LOSS, check immediately"
                lines.append(f"- trades without stop loss: {report.naked}{suffix}")
            try:
                await self.on_issue("\n".join(lines))
            except Exception:  # noqa: BLE001
                log.exception("on_issue callback failed")
        return report

    async def run_forever(self, interval_s: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.reconcile_once()
            except Exception:  # noqa: BLE001
                log.exception("reconciliation failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass
