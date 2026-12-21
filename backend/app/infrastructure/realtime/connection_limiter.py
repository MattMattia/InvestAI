"""
Per-user limit of market sockets across uvicorn workers (L-06, T-1.2.7, D9).

Each open socket is a member of the sorted set ``investai:ws:conns:{user_id}`` whose score is the
end of its lease (Redis server time, ms). One Lua call prunes expired members, checks the count
and adds the new member atomically, so two workers can never both admit the sixth socket. The
heartbeat renews the lease and the socket removes itself on close; the members of a worker that
died expire on their own. A plain ``INCR``/``DECR`` counter would stay inflated after a crash.

Without Redis (``MARKET_STATE_BACKEND=memory``) or while Redis fails, a per-process counter takes
over: the limit then holds per worker only, which is logged with a cooldown.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.infrastructure.cache.redis_market_state import _CooldownLogger

logger = logging.getLogger("investai.ws")

CONNS_KEY_PREFIX = "investai:ws:conns"
FALLBACK_WARNING_COOLDOWN_SECONDS = 30.0

_BACKEND_ERRORS = (RedisError, OSError, TimeoutError)

# Server time keeps every worker on one clock. The key TTL always covers the newest lease, so
# an abandoned set disappears instead of lingering without expiry.
_NOW_MS = """
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
"""

_ACQUIRE_LUA = (
    _NOW_MS
    + """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  return 0
end
redis.call('ZADD', KEYS[1], now_ms + tonumber(ARGV[3]), ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
"""
)

# Upsert on purpose: a member lost to eviction or to an outage is counted again.
_RENEW_LUA = (
    _NOW_MS
    + """
redis.call('ZADD', KEYS[1], now_ms + tonumber(ARGV[2]), ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""
)


def conns_key(user_id: str) -> str:
    return f"{CONNS_KEY_PREFIX}:{user_id}"


@dataclass(frozen=True, slots=True)
class ConnectionLease:
    """One admitted socket; ``shared`` says whether Redis or the local counter holds it."""

    user_id: str
    conn_id: str
    shared: bool


class UserConnectionLimiter:
    def __init__(
        self,
        client: Redis | None,
        *,
        max_per_user: int,
        lease_seconds: float,
    ) -> None:
        self._client = client
        self._max = max_per_user
        self._lease_ms = max(1, int(lease_seconds * 1000))
        self._local: dict[str, set[str]] = {}
        self._fallback = _CooldownLogger(FALLBACK_WARNING_COOLDOWN_SECONDS)
        if client is not None:
            self._acquire = client.register_script(_ACQUIRE_LUA)
            self._renew = client.register_script(_RENEW_LUA)

    def _redis_failed(self, operation: str, exc: BaseException) -> None:
        self._fallback.warning(
            operation,
            "ws_conn_limit_redis_unavailable operation=%s error=%s fallback=local_counter",
            operation,
            type(exc).__name__,
        )

    def _acquire_local(self, user_id: str, conn_id: str) -> ConnectionLease | None:
        members = self._local.setdefault(user_id, set())
        if len(members) >= self._max:
            return None
        members.add(conn_id)
        return ConnectionLease(user_id=user_id, conn_id=conn_id, shared=False)

    async def acquire(self, user_id: str, conn_id: str) -> ConnectionLease | None:
        """Admit the socket, or return None when the user already has the maximum open."""
        if self._client is None:
            return self._acquire_local(user_id, conn_id)
        try:
            admitted = await self._acquire(
                keys=[conns_key(user_id)], args=[conn_id, self._max, self._lease_ms]
            )
        except _BACKEND_ERRORS as exc:
            self._redis_failed("acquire", exc)
            return self._acquire_local(user_id, conn_id)
        if not admitted:
            return None
        return ConnectionLease(user_id=user_id, conn_id=conn_id, shared=True)

    async def renew(self, lease: ConnectionLease) -> None:
        if not lease.shared or self._client is None:
            return
        try:
            await self._renew(keys=[conns_key(lease.user_id)], args=[lease.conn_id, self._lease_ms])
        except _BACKEND_ERRORS as exc:
            self._redis_failed("renew", exc)

    async def release(self, lease: ConnectionLease) -> None:
        if not lease.shared or self._client is None:
            members = self._local.get(lease.user_id)
            if members is not None:
                members.discard(lease.conn_id)
                if not members:
                    del self._local[lease.user_id]
            return
        try:
            await self._client.zrem(conns_key(lease.user_id), lease.conn_id)
        except _BACKEND_ERRORS as exc:
            # The member expires with its lease.
            self._redis_failed("release", exc)
