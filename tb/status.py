"""Runtime status files shared between the bot and the dashboard.

The bot writes three files into the runtime folder:
  status.json     a snapshot rewritten every cycle (its mtime/heartbeat proves it is alive)
  events.jsonl    plain-language activity feed, one JSON object per line
  equity.jsonl    equity history for the chart

The dashboard only reads them, so it keeps working (and says "not responding")
when the bot has crashed or its window was closed. Writers never raise: a
failure to write status must not stop trading.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("tb.status")

REGIME_TEXT = {
    "trending": "market is trending",
    "transition": "market is unclear",
    "ranging": "market is choppy",
    "volatile": "market is very volatile",
}


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class NullStatus:
    """Used when no runtime folder is configured (tests, one-off scripts)."""

    def event(self, *args: Any, **kwargs: Any) -> None: ...
    def snapshot(self, data: dict) -> None: ...
    def equity(self, now: datetime, value: float) -> None: ...


class StatusWriter:
    def __init__(self, directory: str | Path = "runtime", max_bytes: int = 1_000_000,
                 equity_every: int = 300):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.equity_every = equity_every
        self._last_equity: Optional[datetime] = None

    def _append(self, name: str, obj: dict) -> None:
        try:
            path = self.dir / name
            if path.exists() and path.stat().st_size > self.max_bytes:
                path.replace(self.dir / (name + ".old"))
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(obj) + "\n")
        except OSError:
            log.exception("could not write %s", name)

    def event(self, kind: str, msg: str, symbol: Optional[str] = None,
              level: str = "info", now: Optional[datetime] = None) -> None:
        now = now or datetime.now(timezone.utc)
        self._append("events.jsonl", {"ts": iso(now), "kind": kind, "level": level,
                                      "symbol": symbol, "msg": msg})

    def snapshot(self, data: dict) -> None:
        try:
            tmp = self.dir / "status.json.tmp"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.dir / "status.json")
        except OSError:  # e.g. the dashboard has the file open for a moment on Windows
            log.warning("could not write status.json this cycle")

    def equity(self, now: datetime, value: float) -> None:
        if self._last_equity and (now - self._last_equity).total_seconds() < self.equity_every:
            return
        self._last_equity = now
        self._append("equity.jsonl", {"t": int(now.timestamp()), "e": round(value, 2)})


# ---- reading (used by the dashboard) -------------------------------------

def _read_json(path: Path, tries: int = 3) -> Optional[dict]:
    for i in range(tries):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            time.sleep(0.05 * (i + 1))
    return None


def _read_lines(directory: Path, name: str) -> list[dict]:
    rows: list[dict] = []
    for fname in (name + ".old", name):
        path = directory / fname
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a half-written last line is not an error
    return rows


def stale_after(poll_seconds: int) -> int:
    return max(90, 3 * int(poll_seconds) + 30)


def read_status(directory: str | Path, now: Optional[datetime] = None) -> dict:
    """Snapshot plus a computed `state`:
    running | paused | stale | stopped | never_started | unreadable."""
    directory = Path(directory)
    now = now or datetime.now(timezone.utc)
    path = directory / "status.json"
    if not path.exists():
        return {"state": "never_started"}
    data = _read_json(path)
    if not isinstance(data, dict) or "heartbeat" not in data:
        return {"state": "unreadable"}
    try:
        age = max(0, int((now - parse_iso(data["heartbeat"])).total_seconds()))
    except ValueError:
        return {"state": "unreadable"}
    limit = stale_after(data.get("poll_seconds", 30))
    if data.get("stopped"):
        state = "stopped"
    elif age > limit:
        state = "stale"
    elif data.get("paused"):
        state = "paused"
    else:
        state = "running"
    return {**data, "state": state, "heartbeat_age": age, "stale_after": limit}


def read_events(directory: str | Path, limit: int = 100) -> list[dict]:
    """Newest first."""
    rows = _read_lines(Path(directory), "events.jsonl")
    return list(reversed(rows[-limit:]))


def read_equity(directory: str | Path, limit: int = 600) -> list[list[float]]:
    rows = _read_lines(Path(directory), "equity.jsonl")[-limit:]
    return [[r["t"], r["e"]] for r in rows if "t" in r and "e" in r]
