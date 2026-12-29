"""
Market state stores (L-05, T-1.2.5, D1-D3).

``RedisMarketStateStore`` shares one snapshot between uvicorn workers and fences every write
by the leader token with Lua scripts. ``InMemoryMarketStateStore`` keeps the single-process
behaviour: its lock is always granted and it is not ``shared``.

Redis is a single instance with ``volatile-lru`` (S1): any key with a TTL may be evicted, the
lock included, so correctness never depends on a volatile key surviving. Backend errors never
escape: a read misses, ``try_lead`` reports "not leader" and a write reports False.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from app.domain.ports.market_state_store import BarsEntry, MarketSnapshot
from app.infrastructure.cache import codec

logger = logging.getLogger("investai.market_state")

SNAPSHOT_KEY = "investai:market:snapshot"
LOCK_KEY = "investai:lock:market_sync"
REFRESH_KEY = "investai:market:refresh_requested"
BARS_KEY_PREFIX = "investai:market:bars"
BARS_FAIL_KEY_PREFIX = "investai:market:bars_fail"
BARS_LOCK_PREFIX = "investai:lock:bars"
# Pub/Sub notification of a new snapshot (L-06, T-1.2.7). Not a key: it travels in ARGV.
MARKET_EVENTS_CHANNEL_PREFIX = "investai:market:events"

LEASE_MS = 45_000
SNAPSHOT_TTL_SECONDS = 86_400
REFRESH_TTL_SECONDS = 45
BARS_FLIGHT_MS = 5_000

REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
REDIS_MAX_CONNECTIONS = 10
OUTAGE_WARNING_COOLDOWN_SECONDS = 30.0
DECODE_WARNING_COOLDOWN_SECONDS = 60.0

# Renew the own lease, or take a free one. Never touches a lock held by another token.
_TRY_LEAD_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
  return 1
end
return 0
"""

# Write the snapshot and notify subscribers only while the caller still owns the lock
# (L-06, T-1.2.7). The PUBLISH result (receivers) never changes the lease semantics.
_PUBLISH_IF_OWNER_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
  redis.call('PUBLISH', ARGV[4], ARGV[2])
  return 1
end
return 0
"""

# Compare-and-delete: a stale leader never deletes its successor's lock.
_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

_BACKEND_ERRORS = (RedisError, OSError, TimeoutError)


class _CooldownLogger:
    """Logs one WARNING per key and cooldown window."""

    def __init__(self, cooldown_seconds: float) -> None:
        self._cooldown = cooldown_seconds
        self._last: dict[str, float] = {}

    def warning(self, key: str, message: str, *args: Any) -> None:
        now = time.monotonic()
        last = self._last.get(key)
        if last is not None and now - last < self._cooldown:
            return
        self._last[key] = now
        logger.warning(message, *args)


def bars_key(ticker: str, timeframe: str) -> str:
    return f"{BARS_KEY_PREFIX}:{ticker}:{timeframe}"


def bars_fail_key(ticker: str, timeframe: str) -> str:
    return f"{BARS_FAIL_KEY_PREFIX}:{ticker}:{timeframe}"


def bars_lock_key(ticker: str, timeframe: str) -> str:
    return f"{BARS_LOCK_PREFIX}:{ticker}:{timeframe}"


def market_events_channel(client: Redis) -> str:
    """
    Channel of the environment ``client`` is connected to. Redis Pub/Sub ignores the database
    number, unlike keys, so the name carries it: environments that share one server but use
    different databases never exchange snapshots.
    """
    database = client.get_connection_kwargs().get("db") or 0
    return f"{MARKET_EVENTS_CHANNEL_PREFIX}:{database}"


def build_redis_client(url: str) -> Redis:
    """
    Async client with a bounded pool and 1 s socket timeouts (D3). The blocking pool makes a
    burst wait up to 1 s for a free connection instead of failing with "Too many connections".
    """
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=REDIS_MAX_CONNECTIONS,
        timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        health_check_interval=30,
    )
    # from_pool: closing the client also disconnects the pool it owns.
    return Redis.from_pool(pool)


async def wait_for_redis(client: Redis, attempts: int = 5, delay_seconds: float = 1.0) -> None:
    """PING up to ``attempts`` times; raises RuntimeError so startup fails without Redis (D3)."""
    for attempt in range(1, attempts + 1):
        try:
            if await client.ping():
                return
        except _BACKEND_ERRORS as exc:
            logger.warning(
                "market_state_redis_ping_failed attempt=%d/%d error=%s",
                attempt,
                attempts,
                type(exc).__name__,
            )
        if attempt < attempts:
            await asyncio.sleep(delay_seconds)
    raise RuntimeError("MARKET_STATE_BACKEND=redis but Redis did not answer PING")


async def open_market_state(
    backend: str,
    redis_url: str,
    *,
    ping_attempts: int = 5,
    ping_delay_seconds: float = 1.0,
) -> tuple[RedisMarketStateStore | InMemoryMarketStateStore, Redis | None]:
    """
    Build the store selected by ``MARKET_STATE_BACKEND`` (D3). ``redis`` must answer PING or
    startup fails: there is no automatic fallback to ``memory``. The caller closes the client.
    """
    if backend == "memory":
        return InMemoryMarketStateStore(), None
    if backend != "redis":
        raise ValueError(f"unknown MARKET_STATE_BACKEND {backend!r}")
    client = build_redis_client(redis_url)
    try:
        await wait_for_redis(client, attempts=ping_attempts, delay_seconds=ping_delay_seconds)
    except BaseException:
        await client.aclose()
        raise
    return RedisMarketStateStore(client), client


class RedisMarketStateStore:
    """Shared store over one Redis instance; see the module docstring for the guarantees."""

    def __init__(
        self,
        client: Redis,
        *,
        lease_ms: int = LEASE_MS,
        snapshot_ttl_seconds: int = SNAPSHOT_TTL_SECONDS,
    ) -> None:
        self._client = client
        self._lease_ms = lease_ms
        self._snapshot_ttl = snapshot_ttl_seconds
        self._events_channel = market_events_channel(client)
        self._try_lead = client.register_script(_TRY_LEAD_LUA)
        self._publish = client.register_script(_PUBLISH_IF_OWNER_LUA)
        self._release = client.register_script(_RELEASE_LUA)
        self._outage = _CooldownLogger(OUTAGE_WARNING_COOLDOWN_SECONDS)
        self._decode = _CooldownLogger(DECODE_WARNING_COOLDOWN_SECONDS)

    @property
    def shared(self) -> bool:
        return True

    @property
    def client(self) -> Redis:
        return self._client

    def _backend_failed(self, operation: str, exc: BaseException) -> None:
        self._outage.warning(
            operation,
            "market_state_redis_unavailable operation=%s error=%s",
            operation,
            type(exc).__name__,
        )

    async def load_snapshot(self) -> MarketSnapshot | None:
        try:
            raw = await self._client.get(SNAPSHOT_KEY)
        except _BACKEND_ERRORS as exc:
            self._backend_failed("load_snapshot", exc)
            return None
        snapshot = codec.decode_snapshot(raw)
        if raw is not None and snapshot is None:
            self._decode.warning(SNAPSHOT_KEY, "market_state_decode_miss key=%s", SNAPSHOT_KEY)
        return snapshot

    async def try_lead(self, token: str) -> bool:
        try:
            return bool(await self._try_lead(keys=[LOCK_KEY], args=[token, self._lease_ms]))
        except _BACKEND_ERRORS as exc:
            self._backend_failed("try_lead", exc)
            return False

    async def publish_if_owner(self, token: str, snapshot: MarketSnapshot) -> bool:
        try:
            payload = codec.encode_snapshot(snapshot)
        except codec.CodecError as exc:
            logger.warning("market_state_snapshot_not_encodable error=%s", exc)
            return False
        try:
            published = await self._publish(
                keys=[LOCK_KEY, SNAPSHOT_KEY],
                args=[token, payload, self._snapshot_ttl, self._events_channel],
            )
        except _BACKEND_ERRORS as exc:
            self._backend_failed("publish_if_owner", exc)
            return False
        return bool(published)

    async def release(self, token: str) -> bool:
        try:
            return bool(await self._release(keys=[LOCK_KEY], args=[token]))
        except _BACKEND_ERRORS as exc:
            self._backend_failed("release", exc)
            return False

    async def get_bars(self, ticker: str, timeframe: str) -> BarsEntry | None:
        key = bars_key(ticker, timeframe)
        try:
            raw = await self._client.get(key)
        except _BACKEND_ERRORS as exc:
            self._backend_failed("get_bars", exc)
            return None
        entry = codec.decode_bars(raw)
        if raw is not None and entry is None:
            self._decode.warning(key, "market_state_decode_miss key=%s", key)
        return entry

    async def set_bars(
        self, ticker: str, timeframe: str, entry: BarsEntry, ttl_seconds: float
    ) -> None:
        try:
            payload = codec.encode_bars(entry)
        except codec.CodecError as exc:
            logger.warning("market_state_bars_not_encodable error=%s", exc)
            return
        ttl_ms = max(1, int(ttl_seconds * 1000))
        try:
            await self._client.set(bars_key(ticker, timeframe), payload, px=ttl_ms)
        except _BACKEND_ERRORS as exc:
            self._backend_failed("set_bars", exc)

    async def try_bars_flight(self, ticker: str, timeframe: str) -> bool:
        try:
            won = await self._client.set(
                bars_lock_key(ticker, timeframe), "1", nx=True, px=BARS_FLIGHT_MS
            )
        except _BACKEND_ERRORS as exc:
            self._backend_failed("try_bars_flight", exc)
            return False
        return bool(won)

    async def is_bars_failed(self, ticker: str, timeframe: str) -> bool:
        try:
            return await self._client.get(bars_fail_key(ticker, timeframe)) is not None
        except _BACKEND_ERRORS as exc:
            self._backend_failed("is_bars_failed", exc)
            return False

    async def mark_bars_failed(self, ticker: str, timeframe: str, ttl_seconds: float) -> None:
        ttl_ms = max(1, int(ttl_seconds * 1000))
        try:
            await self._client.set(bars_fail_key(ticker, timeframe), "1", px=ttl_ms)
        except _BACKEND_ERRORS as exc:
            self._backend_failed("mark_bars_failed", exc)

    async def request_refresh(self) -> None:
        try:
            await self._client.set(REFRESH_KEY, "1", nx=True, ex=REFRESH_TTL_SECONDS)
        except _BACKEND_ERRORS as exc:
            self._backend_failed("request_refresh", exc)

    async def consume_refresh(self) -> bool:
        try:
            return await self._client.getdel(REFRESH_KEY) is not None
        except _BACKEND_ERRORS as exc:
            self._backend_failed("consume_refresh", exc)
            return False


class InMemoryMarketStateStore:
    """
    Single-process store (``MARKET_STATE_BACKEND=memory``): the lock is always granted and the
    process is its own only reader, so ``shared`` is False and no L1 refresh ever runs.

    ``on_publish`` stands in for Pub/Sub (L-06): it is called synchronously with every published
    snapshot, so the market socket hub fans out without opening any socket.
    """

    def __init__(self, on_publish: Callable[[MarketSnapshot], None] | None = None) -> None:
        self._snapshot: MarketSnapshot | None = None
        self._bars: dict[str, tuple[float, BarsEntry]] = {}
        self._bars_failed: dict[str, float] = {}
        self._refresh_requested = False
        self._on_publish = on_publish

    def set_publish_listener(self, listener: Callable[[MarketSnapshot], None] | None) -> None:
        self._on_publish = listener

    @property
    def shared(self) -> bool:
        return False

    async def load_snapshot(self) -> MarketSnapshot | None:
        return self._snapshot

    async def try_lead(self, token: str) -> bool:
        return True

    async def publish_if_owner(self, token: str, snapshot: MarketSnapshot) -> bool:
        self._snapshot = snapshot
        if self._on_publish is not None:
            self._on_publish(snapshot)
        return True

    async def release(self, token: str) -> bool:
        return True

    async def get_bars(self, ticker: str, timeframe: str) -> BarsEntry | None:
        stored = self._bars.get(bars_key(ticker, timeframe))
        if stored is None or time.monotonic() >= stored[0]:
            return None
        return stored[1]

    async def set_bars(
        self, ticker: str, timeframe: str, entry: BarsEntry, ttl_seconds: float
    ) -> None:
        self._bars[bars_key(ticker, timeframe)] = (time.monotonic() + ttl_seconds, entry)

    async def try_bars_flight(self, ticker: str, timeframe: str) -> bool:
        return True

    async def is_bars_failed(self, ticker: str, timeframe: str) -> bool:
        expires = self._bars_failed.get(bars_fail_key(ticker, timeframe))
        if expires is None or time.monotonic() >= expires:
            return False
        return True

    async def mark_bars_failed(self, ticker: str, timeframe: str, ttl_seconds: float) -> None:
        self._bars_failed[bars_fail_key(ticker, timeframe)] = time.monotonic() + ttl_seconds

    async def request_refresh(self) -> None:
        self._refresh_requested = True

    async def consume_refresh(self) -> bool:
        requested, self._refresh_requested = self._refresh_requested, False
        return requested
