"""
Secondary Redis deduplication helper for Taskiq tasks (L-05, T-1.2.6).

SQL mutations remain the primary correctness guarantee for idempotency. This helper only
reduces duplicate work across at-least-once Redis Streams redeliveries:
- Claim: ``SET key running:{task_id} NX EX 120`` (longer than task timeout=60s, shorter than
  RedisStreamBroker idle_timeout=600s).
- Success: ``SET key done EX 900`` (longer than idle_timeout).
- Release: Lua compare-and-delete so a slow worker never removes another worker's claim.
- Redis outage: logs WARNING and lets the task execute against the idempotent SQL layer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("investai.tasks.idempotency")

IDEMPOTENCY_KEY_PREFIX = "investai:task:idem"
CLAIM_TTL_SECONDS = 120
DONE_TTL_SECONDS = 900

_BACKEND_ERRORS = (RedisError, OSError, TimeoutError)

_RELEASE_CLAIM_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True, slots=True)
class IdempotencyClaim:
    """Outcome of attempting to claim a task deduplication key."""

    acquired: bool
    key: str
    claim_value: str
    degraded: bool = False


def idempotency_key(task_name: str, key: str) -> str:
    return f"{IDEMPOTENCY_KEY_PREFIX}:{task_name}:{key}"


async def acquire_idempotency_key(
    redis_client: Redis,
    *,
    task_name: str,
    key: str,
    task_id: str,
    ttl_seconds: int = CLAIM_TTL_SECONDS,
) -> IdempotencyClaim:
    """Attempt to claim ``(task_name, key)``; degrades open (acquired=True) if Redis fails."""
    full_key = idempotency_key(task_name, key)
    claim_value = f"running:{task_id}"
    try:
        acquired = bool(await redis_client.set(full_key, claim_value, nx=True, ex=ttl_seconds))
    except _BACKEND_ERRORS as exc:
        logger.warning(
            "taskiq_idempotency_claim_degraded task=%s error=%s",
            task_name,
            type(exc).__name__,
        )
        return IdempotencyClaim(
            acquired=True,
            key=full_key,
            claim_value=claim_value,
            degraded=True,
        )
    return IdempotencyClaim(acquired=acquired, key=full_key, claim_value=claim_value)


async def mark_idempotency_done(
    redis_client: Redis,
    claim: IdempotencyClaim,
    *,
    ttl_seconds: int = DONE_TTL_SECONDS,
) -> bool:
    """Mark a completed task key as ``done`` with a TTL exceeding stream idle_timeout."""
    try:
        await redis_client.set(claim.key, "done", ex=ttl_seconds)
        return True
    except _BACKEND_ERRORS as exc:
        logger.warning(
            "taskiq_idempotency_done_failed key=%s error=%s",
            claim.key,
            type(exc).__name__,
        )
        return False


async def release_idempotency_claim(redis_client: Redis, claim: IdempotencyClaim) -> bool:
    """Atomically delete ``claim.key`` only if it still holds ``claim.claim_value``."""
    try:
        return bool(await redis_client.eval(_RELEASE_CLAIM_LUA, 1, claim.key, claim.claim_value))
    except _BACKEND_ERRORS as exc:
        logger.warning(
            "taskiq_idempotency_release_failed key=%s error=%s",
            claim.key,
            type(exc).__name__,
        )
        return False
