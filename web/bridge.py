"""Runs coroutines on the orchestrator's asyncio loop from the web server's worker threads."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable


class Bridge:
    def __init__(self, loop: asyncio.AbstractEventLoop, timeout: float = 60.0) -> None:
        self.loop = loop
        self.timeout = timeout

    def call(self, coro: Awaitable[Any], timeout: float | None = None) -> Any:
        """Block the calling (web) thread until the coroutine finishes on the main loop."""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)  # type: ignore[arg-type]
        try:
            return future.result(timeout or self.timeout)
        except TimeoutError:
            future.cancel()
            raise
