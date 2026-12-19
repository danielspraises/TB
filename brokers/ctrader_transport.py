"""Asyncio client for the cTrader Open API wire protocol.

Frames are a 4-byte big-endian length followed by a serialized ProtoMessage; replies carry the request's
clientMsgId. The transport is independent of the generated classes: all (de)serialising goes through a
`messages` facade (see ctrader_messages.py), which is what the tests replace.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import struct
import uuid
from typing import Any, Callable

from brokers.base import BrokerError

log = logging.getLogger("fx-agent.ctrader")

HOSTS = {"practice": "demo.ctraderapi.com", "live": "live.ctraderapi.com"}
PORT = 5035
MAX_FRAME = 8 * 1024 * 1024
ERROR_MESSAGES = {"ErrorRes", "OrderErrorEvent"}
Listener = Callable[[str, Any], None]


def error_text(msg: Any) -> str:
    code = getattr(msg, "errorCode", "") or "ERROR"
    desc = getattr(msg, "description", "") or ""
    return f"cTrader error {code}" + (f": {desc}" if desc else "")


class CTraderConnection:
    def __init__(
        self,
        host: str,
        port: int,
        messages: Any,
        use_tls: bool = True,
        heartbeat_s: float = 9.0,
        request_timeout: float = 20.0,
        opener: Callable[..., Any] = asyncio.open_connection,
    ) -> None:
        self.host, self.port, self.m = host, port, messages
        self.use_tls, self.heartbeat_s, self.request_timeout, self._open = use_tls, heartbeat_s, request_timeout, opener
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._listeners: list[Listener] = []
        self._tasks: list[asyncio.Task] = []
        self._write_lock = asyncio.Lock()
        self.closed = True

    def add_listener(self, fn: Listener) -> None:
        self._listeners.append(fn)

    async def connect(self) -> None:
        ctx = ssl.create_default_context() if self.use_tls else None
        try:
            self._reader, self._writer = await asyncio.wait_for(self._open(self.host, self.port, ssl=ctx), timeout=self.request_timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            raise ConnectionError(f"cannot reach cTrader at {self.host}:{self.port}: {type(exc).__name__}") from exc
        self.closed = False
        self._tasks = [asyncio.create_task(self._read_loop(), name="ctrader-read"), asyncio.create_task(self._heartbeat_loop(), name="ctrader-heartbeat")]

    async def _send_raw(self, msg: Any, client_msg_id: str | None) -> None:
        if self.closed or self._writer is None:
            raise ConnectionError("cTrader connection is closed")
        data = self.m.wrap(msg, client_msg_id)
        async with self._write_lock:
            try:
                self._writer.write(struct.pack(">I", len(data)) + data)
                await self._writer.drain()
            except (OSError, RuntimeError) as exc:
                self._fail(f"write failed: {type(exc).__name__}")
                raise ConnectionError("cTrader connection lost while sending") from exc

    async def request(self, msg: Any, timeout: float | None = None) -> tuple[str, Any]:
        """Send and wait for the first reply with the same clientMsgId. Error replies raise BrokerError."""
        cid = uuid.uuid4().hex[:16]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[cid] = fut
        try:
            await self._send_raw(msg, cid)
            name, reply = await asyncio.wait_for(fut, timeout or self.request_timeout)
        finally:
            self._pending.pop(cid, None)
        if name in ERROR_MESSAGES:
            raise BrokerError(error_text(reply), payload=reply)
        return name, reply

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                header = await self._reader.readexactly(4)
                (length,) = struct.unpack(">I", header)
                if length > MAX_FRAME:
                    raise ConnectionError(f"frame of {length} bytes refused")
                data = await self._reader.readexactly(length)
                try:
                    name, msg, cid = self.m.unwrap(data)
                except Exception:  # noqa: BLE001 - one bad frame must not kill the connection
                    log.exception("could not decode a cTrader frame")
                    continue
                if name == "HeartbeatEvent":
                    continue
                if cid and cid in self._pending and not self._pending[cid].done():
                    self._pending[cid].set_result((name, msg))
                for fn in list(self._listeners):
                    try:
                        fn(name, msg)
                    except Exception:  # noqa: BLE001
                        log.exception("cTrader listener failed")
        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self._fail(f"connection closed ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001
            self._fail(f"read loop crashed: {type(exc).__name__}")

    async def _heartbeat_loop(self) -> None:
        try:
            while not self.closed:
                await asyncio.sleep(self.heartbeat_s)
                await self._send_raw(self.m.build("Heartbeat"), None)
        except (asyncio.CancelledError, ConnectionError):
            pass

    def _fail(self, why: str) -> None:
        if not self.closed:
            log.warning("cTrader connection down: %s", why)
        self.closed = True
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(why))

    async def close(self) -> None:
        self.closed = True
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        self._fail("closed")
