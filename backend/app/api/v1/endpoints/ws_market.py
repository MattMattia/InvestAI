"""
Authenticated market socket ``/ws/market`` (L-06, T-1.2.7, D2).

The access token arrives in the first message, never in the URL nor a header, so it never
reaches access logs. Validation opens a short database session only for the lookup: a
``Depends(get_db)`` would hold a pooled connection for the socket's whole life. Each socket gets
a timer that fires exactly at the token's ``exp``; an in-band ``auth`` repeats the full
validation and must keep the subject and extend ``exp``.

Accepted residual risk (no revocation list exists): a deactivated account keeps its socket until
``exp`` (at most ``ACCESS_TOKEN_EXPIRE_MINUTES``) or its next renewal. It only receives market
data, which is not the user's own.

Logs carry ``conn_id``, ``user_id``, close code and reason only: incoming text is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, status
from opentelemetry import trace
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import resolve_active_user
from app.api.middleware.trace import request_id_ctx
from app.core import database
from app.core.config import settings
from app.core.security import ExpiredTokenError, InvalidTokenError, decode_token
from app.infrastructure.realtime.connection_limiter import ConnectionLease
from app.infrastructure.realtime.ws_frames import (
    WsErrorCode,
    auth_ok_frame,
    error_frame,
    ping_frame,
)
from app.infrastructure.realtime.ws_market_hub import ConflatingOutbox, MarketWebSocketHub
from app.schemas.token import TokenType

logger = logging.getLogger("investai.ws")

router = APIRouter()

WS_MARKET_PATH = "/ws/market"

# Application close codes (4000-4999 are private use).
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_IDLE = 4408
CLOSE_TOO_MANY = 4429
CLOSE_POLICY = 1008
CLOSE_TOO_BIG = 1009
CLOSE_INTERNAL = 1011
CLOSE_TRY_AGAIN = 1013


@dataclass(frozen=True, slots=True)
class _Identity:
    user_id: str
    exp: datetime


@dataclass(frozen=True, slots=True)
class _Rejection:
    code: int
    error: WsErrorCode | None


class _ClientGone(Exception):
    """The client disconnected; nothing must be sent back."""


async def _validate_token(token: str) -> _Identity | _Rejection:
    """
    Same checks as the HTTP API (``resolve_active_user``): signature, fixed algorithm, required
    claims, access type, existing and active user. The token is decoded first to tell an
    expired token apart and to read ``exp``.
    """
    try:
        payload = decode_token(token, expected_type=TokenType.ACCESS)
    except ExpiredTokenError:
        return _Rejection(CLOSE_UNAUTHORIZED, WsErrorCode.TOKEN_EXPIRED)
    except InvalidTokenError:
        return _Rejection(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_FAILED)
    try:
        async with database.AsyncSessionLocal() as db:
            user = await resolve_active_user(token, db)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            return _Rejection(CLOSE_FORBIDDEN, WsErrorCode.AUTH_FAILED)
        return _Rejection(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_FAILED)
    except (SQLAlchemyError, OSError) as exc:
        logger.error("ws_market_auth_backend_error error=%s", type(exc).__name__)
        return _Rejection(CLOSE_INTERNAL, None)
    return _Identity(user_id=str(user.id), exp=payload.exp)


class MarketSocketSession:
    """
    One socket: first-message auth, then a reader, a writer, a heartbeat and an expiry timer.
    Every exit path goes through ``request_close``; ``serve`` then stops the tasks, sends the
    close (bounded) and unregisters from the hub and the per-user limit.

    Timeouts use ``asyncio.timeout`` and never ``asyncio.wait_for``: on Python 3.11 the latter
    swallows a cancellation that races with the inner operation finishing, which would leave a
    writer running after ``_stop_tasks`` cancelled it.
    """

    def __init__(self, websocket: WebSocket, hub: MarketWebSocketHub) -> None:
        loop = asyncio.get_running_loop()
        self.conn_id = uuid.uuid4().hex
        self._ws = websocket
        self._hub = hub
        self._limits = hub.limits
        self._outbox = ConflatingOutbox()
        self._close_request: asyncio.Future[_Rejection | None] = loop.create_future()
        self._finished: asyncio.Future[None] = loop.create_future()
        self._tasks: set[asyncio.Task[None]] = set()
        self._expiry: asyncio.Task[None] | None = None
        self._client_gone = False
        self._identity: _Identity | None = None
        self._lease: ConnectionLease | None = None
        self._last_seen = time.monotonic()
        self._inbound: deque[float] = deque()

    # -- HubSession ----------------------------------------------------------------------------

    @property
    def finished(self) -> asyncio.Future[None]:
        return self._finished

    def deliver(self, frame: str) -> None:
        self._outbox.offer(frame, snapshot=True)

    def request_close(self, code: int | None, error: object | None = None) -> None:
        """``code=None``: the client is gone. Only the first request counts."""
        if self._close_request.done():
            return
        if code is None:
            self._close_request.set_result(None)
            return
        self._close_request.set_result(
            _Rejection(code, error if isinstance(error, WsErrorCode) else None)
        )

    # -- lifecycle -----------------------------------------------------------------------------

    def _spawn(self, coro: Any, name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=f"ws-market-{name}-{self.conn_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def serve(self) -> None:
        rejection: _Rejection | None = None
        try:
            await self._ws.accept()
            self._spawn(self._run_protocol(), "protocol")
            rejection = await self._close_request
            await self._stop_tasks()
            if rejection is not None and not self._client_gone:
                await self._close(rejection)
        finally:
            await self._stop_tasks()
            # A cancelled task keeps its traceback, whose frames point back at this session:
            # drop every reference so the session is freed by refcount, not by a full GC pass.
            self._tasks.clear()
            self._expiry = None
            self._hub.close_session(self)
            if self._lease is not None:
                await self._hub.limiter.release(self._lease)
            if not self._finished.done():
                self._finished.set_result(None)
            logger.info(
                "ws_market_closed conn_id=%s user_id=%s code=%s reason=%s",
                self.conn_id,
                self._identity.user_id if self._identity else "",
                rejection.code if rejection else "client",
                rejection.error.value if rejection and rejection.error else "",
            )

    async def _stop_tasks(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _close(self, rejection: _Rejection) -> None:
        """Best effort: an error frame, then the close frame, each bounded."""
        timeout = self._limits.close_timeout_seconds
        error = rejection.error
        with contextlib.suppress(Exception):
            if error is not None and error is not WsErrorCode.SLOW_CONSUMER:
                async with asyncio.timeout(timeout):
                    await self._ws.send_text(error_frame(error))
        with contextlib.suppress(Exception):
            reason = error.value if error is not None else ""
            async with asyncio.timeout(timeout):
                await self._ws.close(code=rejection.code, reason=reason)

    # -- protocol ------------------------------------------------------------------------------

    async def _run_protocol(self) -> None:
        try:
            await self._authenticate_first()
            await self._read_loop()
        except _ClientGone:
            self._client_gone = True
            self.request_close(None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("ws_market_session_failed conn_id=%s", self.conn_id)
            self.request_close(CLOSE_INTERNAL)

    async def _receive(self, timeout: float | None = None) -> dict[str, Any] | _Rejection:
        """Next client message as a dict, or the rejection it deserves (size, shape, rate)."""
        try:
            async with asyncio.timeout(timeout):
                message = await self._ws.receive()
        except WebSocketDisconnect as exc:
            raise _ClientGone from exc
        if message["type"] == "websocket.disconnect":
            raise _ClientGone
        now = time.monotonic()
        self._inbound.append(now)
        while self._inbound and now - self._inbound[0] > self._limits.message_window_seconds:
            self._inbound.popleft()
        if len(self._inbound) > self._limits.max_messages_per_window:
            return _Rejection(CLOSE_POLICY, WsErrorCode.RATE_LIMITED)
        text = message.get("text")
        raw = text.encode("utf-8") if text is not None else message.get("bytes") or b""
        if len(raw) > self._limits.max_message_bytes:
            return _Rejection(CLOSE_TOO_BIG, WsErrorCode.MESSAGE_TOO_LARGE)
        if text is None:
            return _Rejection(CLOSE_POLICY, WsErrorCode.INVALID_MESSAGE)
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):  # deeply nested JSON fits in the size limit
            return _Rejection(CLOSE_POLICY, WsErrorCode.INVALID_MESSAGE)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("type"), str):
            return _Rejection(CLOSE_POLICY, WsErrorCode.INVALID_MESSAGE)
        return parsed

    async def _authenticate_first(self) -> None:
        tracer = trace.get_tracer("investai.ws")
        outcome = "error"
        with tracer.start_as_current_span("ws.auth") as span:
            span.set_attribute("investai.ws.conn_id", self.conn_id)
            try:
                try:
                    message = await self._receive(self._limits.auth_timeout_seconds)
                except TimeoutError:
                    outcome = WsErrorCode.AUTH_REQUIRED.value
                    self.request_close(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_REQUIRED)
                    return
                if isinstance(message, _Rejection):
                    if message.error is WsErrorCode.MESSAGE_TOO_LARGE:
                        outcome = message.error.value
                        self.request_close(message.code, message.error)
                    else:
                        outcome = WsErrorCode.AUTH_REQUIRED.value
                        self.request_close(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_REQUIRED)
                    return
                token = message.get("token")
                if message["type"] != "auth" or not isinstance(token, str):
                    outcome = WsErrorCode.AUTH_REQUIRED.value
                    self.request_close(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_REQUIRED)
                    return
                result = await _validate_token(token)
                if isinstance(result, _Rejection):
                    outcome = result.error.value if result.error is not None else "backend_error"
                    self.request_close(result.code, result.error)
                    return
                span.set_attribute("enduser.id", result.user_id)
                lease = await self._hub.limiter.acquire(result.user_id, self.conn_id)
                if lease is None:
                    self._identity = result
                    outcome = WsErrorCode.TOO_MANY_CONNECTIONS.value
                    self.request_close(CLOSE_TOO_MANY, WsErrorCode.TOO_MANY_CONNECTIONS)
                    return
                self._identity, self._lease = result, lease
                self._last_seen = time.monotonic()
                try:
                    async with asyncio.timeout(self._limits.send_timeout_seconds):
                        await self._ws.send_text(auth_ok_frame(result.exp))
                except TimeoutError:
                    outcome = WsErrorCode.SLOW_CONSUMER.value
                    self.request_close(CLOSE_POLICY, WsErrorCode.SLOW_CONSUMER)
                    return
                outcome = "ok"
                logger.info(
                    "ws_market_authenticated conn_id=%s user_id=%s",
                    self.conn_id,
                    result.user_id,
                )
            except _ClientGone:
                outcome = "client_gone"
                raise
            finally:
                span.set_attribute("investai.ws.outcome", outcome)
        # Spawned outside the span: a task copies the context, and these live as long as the socket.
        self._spawn(self._write_loop(), "writer")
        self._hub.activate(self)
        self._arm_expiry(result.exp)
        self._spawn(self._heartbeat_loop(), "heartbeat")

    async def _read_loop(self) -> None:
        while not self._close_request.done():
            message = await self._receive()
            if isinstance(message, _Rejection):
                self.request_close(message.code, message.error)
                return
            if message["type"] == "pong":
                self._last_seen = time.monotonic()
            elif message["type"] == "auth" and isinstance(message.get("token"), str):
                await self._renew(message["token"])
            else:
                self.request_close(CLOSE_POLICY, WsErrorCode.INVALID_MESSAGE)
                return

    async def _renew(self, token: str) -> None:
        current = self._identity
        assert current is not None
        result = await _validate_token(token)
        if isinstance(result, _Rejection):
            self.request_close(result.code, result.error)
            return
        if result.user_id != current.user_id or result.exp <= current.exp:
            self.request_close(CLOSE_UNAUTHORIZED, WsErrorCode.AUTH_FAILED)
            return
        self._identity = result
        self._last_seen = time.monotonic()
        self._arm_expiry(result.exp)
        self._outbox.offer(auth_ok_frame(result.exp), snapshot=False)

    # -- background tasks ----------------------------------------------------------------------

    def _arm_expiry(self, exp: datetime) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry = self._spawn(self._expire_at(exp), "expiry")

    async def _expire_at(self, exp: datetime) -> None:
        await asyncio.sleep(max(0.0, exp.timestamp() - time.time()))
        self.request_close(CLOSE_UNAUTHORIZED, WsErrorCode.TOKEN_EXPIRED)

    async def _write_loop(self) -> None:
        while True:
            frame = await self._outbox.take()
            try:
                async with asyncio.timeout(self._limits.send_timeout_seconds):
                    await self._ws.send_text(frame)
            except TimeoutError:
                self.request_close(CLOSE_POLICY, WsErrorCode.SLOW_CONSUMER)
                return
            except (WebSocketDisconnect, RuntimeError, OSError):
                self._client_gone = True
                self.request_close(None)
                return

    async def _heartbeat_loop(self) -> None:
        limits = self._limits
        next_ping = time.monotonic() + limits.ping_interval_seconds
        while True:
            now = time.monotonic()
            idle_deadline = self._last_seen + limits.idle_timeout_seconds
            if now >= idle_deadline:
                self.request_close(CLOSE_IDLE)
                return
            if now >= next_ping:
                self._outbox.offer(ping_frame(), snapshot=False)
                if self._lease is not None:
                    await self._hub.limiter.renew(self._lease)
                next_ping = now + limits.ping_interval_seconds
            await asyncio.sleep(max(0.0, min(next_ping, idle_deadline) - time.monotonic()))


@router.websocket(WS_MARKET_PATH)
async def market_socket(websocket: WebSocket) -> None:
    hub: MarketWebSocketHub | None = getattr(websocket.app.state, "market_ws_hub", None)
    if hub is None:
        await websocket.close(code=CLOSE_TRY_AGAIN)
        return
    origin = websocket.headers.get("origin")
    # A missing Origin is accepted: CSWSH needs a browser, and browsers always send it.
    if origin is not None and origin not in settings.WS_ALLOWED_ORIGINS:
        logger.warning("ws_market_rejected reason=%s", WsErrorCode.FORBIDDEN_ORIGIN.value)
        await websocket.close(code=CLOSE_POLICY)
        return
    session = MarketSocketSession(websocket, hub)
    if not hub.try_open(session):
        logger.warning("ws_market_rejected reason=worker_limit")
        await websocket.close(code=CLOSE_TRY_AGAIN)
        return
    context = request_id_ctx.set(session.conn_id)
    try:
        await session.serve()
    finally:
        request_id_ctx.reset(context)
