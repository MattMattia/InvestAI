"""
Verification task for Taskiq + Redis + PostgreSQL idempotent persistence (L-05, T-1.2.6).

Registered intentionally without a ``schedule`` label: the single periodic writer of MTM
prices remains the Uvicorn sync leader (D1).
"""

from __future__ import annotations

import logging
from typing import Annotated

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import Context, TaskiqDepends

from app.infrastructure.cache.codec import decode_snapshot
from app.infrastructure.cache.redis_market_state import SNAPSHOT_KEY
from app.infrastructure.tasks.broker import broker
from app.infrastructure.tasks.dependencies import get_task_db_session, get_task_redis
from app.infrastructure.tasks.idempotency import (
    acquire_idempotency_key,
    mark_idempotency_done,
    release_idempotency_claim,
)
from app.services.market_price_sync import MarketPriceSync

logger = logging.getLogger("investai.tasks.market")

_TASK_NAME = "persist_cached_market_prices"
_BACKEND_ERRORS = (RedisError, OSError, TimeoutError)


@broker.task(timeout=60)
async def persist_cached_market_prices(
    context: Annotated[Context, TaskiqDepends()],
    session: Annotated[AsyncSession, TaskiqDepends(get_task_db_session)],
    redis_client: Annotated[Redis, TaskiqDepends(get_task_redis)],
) -> int:
    """
    Read the shared market snapshot from Redis and persist real prices idempotently.

    SQL (``MarketPriceSync.persist_in_session`` with ``acquire_writer_slot``) is the
    primary idempotency guarantee; Redis deduplication on ``snapshot.generated_at`` is
    a secondary optimization.
    """
    try:
        raw = await redis_client.get(SNAPSHOT_KEY)
    except _BACKEND_ERRORS as exc:
        logger.warning("market_task_snapshot_read_failed error=%s", type(exc).__name__)
        return 0

    snapshot = decode_snapshot(raw)
    if raw is not None and snapshot is None:
        logger.warning("market_task_snapshot_unreadable key=%s", SNAPSHOT_KEY)
    if snapshot is None or not snapshot.real_prices:
        return 0

    claim = await acquire_idempotency_key(
        redis_client,
        task_name=_TASK_NAME,
        key=snapshot.generated_at.isoformat(),
        task_id=context.message.task_id,
    )
    if not claim.acquired:
        return 0

    try:
        written = await MarketPriceSync.persist_in_session(session, snapshot.real_prices)
    except Exception:
        await release_idempotency_claim(redis_client, claim)
        raise

    if written > 0:
        await mark_idempotency_done(redis_client, claim)
    else:
        await release_idempotency_claim(redis_client, claim)
    return written
