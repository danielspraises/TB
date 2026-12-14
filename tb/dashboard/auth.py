"""Dashboard password handling.

The password is never stored in plain text: `dashboard_auth.json` holds a random
salt and a PBKDF2-SHA256 hash. Wrong guesses are rate-limited so a stranger who
somehow reaches the page cannot guess their way in. A file that exists but is
unreadable counts as "password required, nobody can match it" (fail closed).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Optional

ITERATIONS = 240_000
MIN_LENGTH = 10
_INVALID = {"invalid": True}


def make_record(password: str) -> dict:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return {"v": 1, "iter": ITERATIONS, "salt": salt.hex(), "hash": digest.hex()}


def check_password(password: str, record: dict) -> bool:
    if not isinstance(record, dict) or record.get("invalid"):
        return False
    try:
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["hash"])
        iterations = int(record["iter"])
    except (KeyError, ValueError, TypeError):
        return False
    if iterations < 10_000:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return hmac.compare_digest(actual, expected)


def load_record(path: str | Path) -> Optional[dict]:
    """None = no password file. A broken file returns a record nothing can match."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and {"salt", "hash", "iter"} <= set(data):
            return data
    except (OSError, ValueError):
        pass
    return dict(_INVALID)


def save_record(path: str | Path, password: str) -> None:
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(make_record(password)), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def password_problem(password: str) -> Optional[str]:
    if len(password) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if len(set(password)) < 4:
        return "That password is too repetitive."
    if password.lower() in {"password123", "1234567890", "qwertyuiop", "0123456789"}:
        return "That password is too easy to guess."
    return None


class Lockout:
    """After `max_fails` wrong passwords in `window` seconds, refuse everything
    from that client for `lock` seconds, even the right password."""

    def __init__(self, max_fails: int = 5, window: int = 60, lock: int = 60):
        self.max_fails, self.window, self.lock = max_fails, window, lock
        self._fails: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def retry_after(self, key: str, now: Optional[float] = None) -> int:
        now = time.monotonic() if now is None else now
        until = self._locked_until.get(key, 0)
        if until > now:
            return int(until - now) + 1
        self._locked_until.pop(key, None)
        return 0

    def failed(self, key: str, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        recent = [t for t in self._fails.get(key, []) if now - t < self.window] + [now]
        self._fails[key] = recent
        if len(recent) >= self.max_fails:
            self._locked_until[key] = now + self.lock
            self._fails.pop(key, None)
        if len(self._fails) > 1000:  # never let a flood grow memory without bound
            self._fails.clear()

    def succeeded(self, key: str) -> None:
        self._fails.pop(key, None)
