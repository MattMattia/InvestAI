"""
In-process ASGI WebSocket client for the ``/ws/market`` tests (L-06, T-1.2.7).

Starlette's ``TestClient`` runs the app on a portal thread with its own event loop, so a hub
built on ``fakeredis`` in the test loop could not be shared with it. This client drives the
ASGI app directly on the test's loop, which also lets a test stall the socket (slow consumer)
and observe the exact close code.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

DEFAULT_TIMEOUT = 3.0


class HandshakeRejected(Exception):
    """The app closed the socket before accepting it (HTTP 403 on a real server)."""

    def __init__(self, code: int) -> None:
        super().__init__(f"handshake rejected with code {code}")
        self.code = code


class ServerClosed(Exception):
    """The server closed an accepted socket."""

    def __init__(self, code: int) -> None:
        super().__init__(f"server closed the socket with code {code}")
        self.code = code


class AsgiWebSocket:
    """One client socket. ``stall_after`` makes server sends block after that many frames."""

    def __init__(
        self,
        app: Any,
        path: str = "/ws/market",
        *,
        origin: str | None = None,
        stall_after: int | None = None,
    ) -> None:
        headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        self._scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "scheme": "ws",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 50000),
            "root_path": "",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers,
            "subprotocols": [],
            "extensions": {},
            "state": {},
        }
        self._app = app
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._stall = asyncio.Event() if stall_after is not None else None
        self._stall_after = stall_after or 0
        self._sent = 0
        self.close_code: int | None = None
        self.task: asyncio.Task[None] | None = None

    async def _receive(self) -> dict[str, Any]:
        return await self._to_app.get()

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.send":
            self._sent += 1
            if self._stall is not None and self._sent > self._stall_after:
                await self._stall.wait()
        await self._from_app.put(message)

    async def _run(self) -> None:
        await self._app(self._scope, self._receive, self._send)

    async def connect(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.task = asyncio.create_task(self._run())
        await self._to_app.put({"type": "websocket.connect"})
        message = await asyncio.wait_for(self._from_app.get(), timeout)
        if message["type"] == "websocket.close":
            self.close_code = message.get("code", 1000)
            raise HandshakeRejected(self.close_code)
        if message["type"] == "websocket.http.response.start":
            raise HandshakeRejected(message["status"])
        assert message["type"] == "websocket.accept", message

    async def send_text(self, text: str) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        await self._to_app.put({"type": "websocket.receive", "bytes": data})

    async def send_json(self, payload: dict[str, Any]) -> None:
        await self.send_text(json.dumps(payload))

    async def authenticate(self, token: str) -> None:
        await self.send_json({"type": "auth", "token": token})

    async def receive_raw(self, timeout: float = DEFAULT_TIMEOUT) -> str:
        message = await asyncio.wait_for(self._from_app.get(), timeout)
        if message["type"] == "websocket.close":
            self.close_code = message.get("code", 1000)
            raise ServerClosed(self.close_code)
        assert message["type"] == "websocket.send", message
        return message["text"]

    async def receive_json(self, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        return json.loads(await self.receive_raw(timeout))

    async def receive_until_closed(self, timeout: float = DEFAULT_TIMEOUT) -> list[dict[str, Any]]:
        """Collect frames until the server closes; returns them, ``close_code`` is set."""
        frames: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("the server did not close the socket")
            try:
                frames.append(await self.receive_json(remaining))
            except ServerClosed:
                return frames

    async def disconnect(self, code: int = 1000) -> None:
        await self._to_app.put({"type": "websocket.disconnect", "code": code})
        if self.task is not None:
            await asyncio.wait_for(self.task, DEFAULT_TIMEOUT)

    async def wait_finished(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        assert self.task is not None
        await asyncio.wait_for(asyncio.shield(self.task), timeout)
