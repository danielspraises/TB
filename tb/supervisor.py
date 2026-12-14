"""Keeps a program running: restarts it if it crashes, leaves it stopped if it
exited cleanly (for example after the Emergency stop button)."""

import subprocess
import sys
import time
from collections.abc import Callable


def supervise(
    cmd: list[str],
    *,
    name: str = "bot",
    first_delay: float = 30.0,
    max_delay: float = 300.0,
    healthy_after: float = 600.0,
    run: Callable[[list[str]], int] = lambda c: subprocess.call(c),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
    max_restarts: int | None = None,
) -> int:
    """Run cmd until it exits with code 0. Any other exit is restarted after a
    growing pause (30s, 60s, ... up to 5 min). A run that lasted longer than
    `healthy_after` seconds resets the pause. Returns the final exit code."""
    delay = first_delay
    restarts = 0
    while True:
        started = clock()
        code = run(cmd)
        if code == 0:
            log(f"{name} stopped normally. Not restarting.")
            return 0
        if clock() - started >= healthy_after:
            delay = first_delay
        restarts += 1
        if max_restarts is not None and restarts > max_restarts:
            log(f"{name} keeps failing (exit {code}). Giving up.")
            return code
        log(f"{name} exited with code {code}. Restarting in {int(delay)} seconds.")
        sleep(delay)
        delay = min(delay * 2, max_delay)


if __name__ == "__main__":
    sys.exit(supervise(sys.argv[1:]))
