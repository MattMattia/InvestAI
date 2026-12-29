"""
Per-worker fan-out of market snapshots to ``/ws/market`` sockets (L-06, T-1.2.7, D1/D3).

One subscriber task per worker listens on ``investai:market:events:<db>`` with a dedicated Redis
client (never the store's bounded pool). The database number scopes the channel to one
environment, because Pub/Sub itself ignores it. Pub/Sub does not persist: the event only says that a
newer snapshot exists, and every gap is covered by re-reading the snapshot key right after each
SUBSCRIBE. Each new snapshot is adopted by the worker's L1 copy, serialized once and offered to
every socket's two-slot outbox without ever awaiting a socket.

With ``MARKET_STATE_BACKEND=memory`` the in-memory store calls :meth:`publish_local` itself
and no socket to Redis is opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

from app.domain.ports.market_state_store import MarketSnapshot, MarketStateStore
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.infrastructure.cache import codec
from app.infrastructure.cache.redis_market_state import (
    REDIS_SOCKET_TIMEOUT_SECONDS,
    _CooldownLogger,
    market_events_channel,
)
from app.infrastructure.realtime.connection_limiter import UserConnectionLimiter
from app.infrastructure.realtime.ws_frames import snapshot_frame

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger("investai.ws")

SUBSCRIBE_CONFIRM_TIMEOUT_SECONDS = 5.0
POLL_TIMEOUT_SECONDS = 1.0
LOG_COOLDOWN_SECONDS = 30.0
OUTBOX_CAPACITY = 2

_BACKEND_ERRORS = (RedisError, OSError, TimeoutError)


@dataclass(frozen=True, slots=True)
class WsLimits:
    """Timings and limits of one worker's market sockets; tests shrink the timings."""

    auth_timeout_seconds: float = 5.0
    ping_interval_seconds: float = 30.0
    idle_timeout_seconds: float = 90.0
    send_timeout_seconds: float = 5.0
    close_timeout_seconds: float = 1.0
    max_message_bytes: int = 4096
    max_messages_per_window: int = 10
    message_window_seconds: float = 10.0
    max_connections_per_user: int = 5
    max_connections_per_worker: int = 250
    lease_seconds: float = 90.0
    stop_timeout_seconds: float = 5.0

    @classmethod
    def from_settings(cls, settings: Settings) -> WsLimits:
        return cls(
            auth_timeout_seconds=settings.WS_AUTH_TIMEOUT_SECONDS,
            max_message_bytes=settings.WS_MAX_MESSAGE_BYTES,
            max_connections_per_user=settings.WS_MAX_CONNECTIONS_PER_USER,
            max_connections_per_worker=settings.WS_MAX_CONNECTIONS_PER_WORKER,
        )


class ConflatingOutbox:
    """
    Bounded queue of frames for one socket (capacity 2). Every snapshot frame is the full
    market state, so when the outbox is full the oldest pending snapshot is dropped in favour
    of the new frame: conflation without loss. Control frames (ping, auth.ok) are never
    dropped while a snapshot can make room.
    """

    def __init__(self, capacity: int = OUTBOX_CAPACITY) -> None:
        self._capacity = capacity
        self._items: deque[tuple[bool, str]] = deque()
        self._ready = asyncio.Event()

    def __len__(self) -> int:
        return len(self._items)

    def offer(self, frame: str, *, snapshot: bool) -> None:
        if len(self._items) >= self._capacity:
            oldest_snapshot = next((item for item in self._items if item[0]), None)
            if oldest_snapshot is not None:
                self._items.remove(oldest_snapshot)
            else:
                self._items.popleft()
        self._items.append((snapshot, frame))
        self._ready.set()

    async def take(self) -> str:
        while not self._items:
            self._ready.clear()
            await self._ready.wait()
        return self._items.popleft()[1]


class HubSession(Protocol):
    """What the hub needs from one socket session (implemented by the endpoint)."""

    def deliver(self, frame: str) -> None: ...

    def request_close(self, code: int | None, error: object | None = None) -> None: ...

    @property
    def finished(self) -> asyncio.Future[None]: ...


def build_pubsub_client(redis_url: str) -> Redis:
    """
    Dedicated client for the subscription. No read timeout: the subscriber polls with its own
    timeout, and a 1 s socket timeout would break an idle subscription.
    """
    return Redis.from_url(
        redis_url,
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_keepalive=True,
        health_check_interval=30,
    )


class MarketWebSocketHub:
    def __init__(
        self,
        store: MarketStateStore,
        *,
        limits: WsLimits | None = None,
        redis_client: Redis | None = None,
        pubsub_client_factory: Callable[[], Redis] | None = None,
        channel: str | None = None,
        backoff_min_seconds: float = 1.0,
        backoff_max_seconds: float = 15.0,
    ) -> None:
        self.limits = limits or WsLimits()
        self.limiter = UserConnectionLimiter(
            redis_client,
            max_per_user=self.limits.max_connections_per_user,
            lease_seconds=self.limits.lease_seconds,
        )
        self._store = store
        self._pubsub_client_factory = pubsub_client_factory
        # None until the first connection: the subscription client's database selects it.
        self._channel = channel
        self._backoff_min = backoff_min_seconds
        self._backoff_max = backoff_max_seconds
        self._sessions: set[HubSession] = set()
        self._active: set[HubSession] = set()
        self._subscriber: asyncio.Task[None] | None = None
        self._subscribed = asyncio.Event()
        self._stopping = False
        self._outage = _CooldownLogger(LOG_COOLDOWN_SECONDS)
        self._decode = _CooldownLogger(LOG_COOLDOWN_SECONDS)
        self.latest: tuple[MarketSnapshot, str] | None = None
        self.subscriptions = 0
        self.reconnects = 0

    # -- lifecycle ---------------------------------------------------------------------------

    async def start(self) -> None:
        set_listener = getattr(self._store, "set_publish_listener", None)
        if not self._store.shared and set_listener is not None:
            set_listener(self.publish_local)
            return
        if self._pubsub_client_factory is None:
            logger.warning("ws_market_hub_without_subscription")
            return
        self._subscriber = asyncio.create_task(self._subscribe_loop(), name="ws-market-subscriber")

    async def stop(self) -> None:
        """Stop the subscriber, close every socket with 1001 and wait for them (bounded)."""
        self._stopping = True
        set_listener = getattr(self._store, "set_publish_listener", None)
        if not self._store.shared and set_listener is not None:
            set_listener(None)
        if self._subscriber is not None:
            self._subscriber.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._subscriber
            self._subscriber = None
        self._subscribed.clear()
        sessions = tuple(self._sessions)
        for session in sessions:
            session.request_close(1001)
        if sessions:
            await asyncio.wait(
                [session.finished for session in sessions],
                timeout=self.limits.stop_timeout_seconds,
            )

    async def wait_subscribed(self, timeout: float) -> None:
        await asyncio.wait_for(self._subscribed.wait(), timeout)

    # -- sessions ----------------------------------------------------------------------------

    @property
    def active_connections(self) -> int:
        return len(self._active)

    def try_open(self, session: HubSession) -> bool:
        """Reserve a worker slot before the handshake is accepted (counts unauthenticated)."""
        if self._stopping or len(self._sessions) >= self.limits.max_connections_per_worker:
            return False
        self._sessions.add(session)
        return True

    def activate(self, session: HubSession) -> None:
        """Start the fan-out to an authenticated socket, beginning with the hub's snapshot."""
        self._active.add(session)
        if self.latest is not None:
            session.deliver(self.latest[1])

    def close_session(self, session: HubSession) -> None:
        self._active.discard(session)
        self._sessions.discard(session)

    # -- fan-out -----------------------------------------------------------------------------

    def publish_local(self, snapshot: MarketSnapshot) -> bool:
        """Adopt and fan out a snapshot newer than the last one sent; returns whether it was."""
        latest = self.latest
        if latest is not None and snapshot.generated_at <= latest[0].generated_at:
            return False
        PublicMarket10YProvider.adopt_snapshot(snapshot)
        frame = snapshot_frame(snapshot, PublicMarket10YProvider.freshness_payload())
        self.latest = (snapshot, frame)
        for session in tuple(self._active):
            session.deliver(frame)
        return True

    def _on_message(self, data: bytes | str) -> None:
        snapshot = codec.decode_snapshot(data)
        if snapshot is None:
            self._decode.warning("event", "ws_market_event_decode_miss channel=%s", self._channel)
            return
        self.publish_local(snapshot)

    async def _resync(self) -> None:
        snapshot = await self._store.load_snapshot()
        if snapshot is not None:
            self.publish_local(snapshot)

    # -- subscription ------------------------------------------------------------------------

    async def _await_confirmation(self, pubsub: PubSub) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SUBSCRIBE_CONFIRM_TIMEOUT_SECONDS
        while loop.time() < deadline:
            message = await pubsub.get_message(timeout=POLL_TIMEOUT_SECONDS)
            if message is not None and message.get("type") == "subscribe":
                return
        raise TimeoutError("SUBSCRIBE was not confirmed")

    async def _listen_once(self) -> None:
        """One connection: SUBSCRIBE, resync from the key, then relay events until it fails."""
        assert self._pubsub_client_factory is not None
        client = self._pubsub_client_factory()
        channel = self._channel = self._channel or market_events_channel(client)
        pubsub = client.pubsub()
        try:
            await pubsub.subscribe(channel)
            await self._await_confirmation(pubsub)
            self.subscriptions += 1
            self._subscribed.set()
            # Read after subscribing, so nothing published in between is lost.
            await self._resync()
            while True:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=POLL_TIMEOUT_SECONDS
                )
                if message is not None and message.get("type") == "message":
                    self._on_message(message["data"])
        finally:
            self._subscribed.clear()
            with contextlib.suppress(*_BACKEND_ERRORS):
                await pubsub.aclose()
            with contextlib.suppress(*_BACKEND_ERRORS):
                await client.aclose()

    async def _subscribe_loop(self) -> None:
        delay = self._backoff_min
        while True:
            subscribed_before = self.subscriptions
            try:
                await self._listen_once()
            except _BACKEND_ERRORS as exc:
                self.reconnects += 1
                self._outage.warning(
                    "subscribe",
                    "ws_market_subscription_lost channel=%s error=%s",
                    self._channel,
                    type(exc).__name__,
                )
            except Exception:
                # A bug must not silence the worker's only subscription: log and resubscribe.
                self.reconnects += 1
                logger.exception("ws_market_subscriber_failed channel=%s", self._channel)
            if self.subscriptions > subscribed_before:
                delay = self._backoff_min
            # Jitter spreads the workers' reconnections; not a security decision.
            await asyncio.sleep(delay * random.uniform(0.5, 1.0))  # noqa: S311
            delay = min(delay * 2, self._backoff_max)
