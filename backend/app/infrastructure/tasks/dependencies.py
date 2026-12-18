"""
Async dependency injection providers for Taskiq tasks (L-05, T-1.2.6).

Reuses the process-wide SQLAlchemy engine and session factory stored on ``context.state``
by ``WORKER_STARTUP`` (respecting the I5 connection budget).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import Context, TaskiqDepends

from app.core import database
from app.core.config import settings
from app.infrastructure.cache.redis_market_state import build_redis_client


async def get_task_db_session(
    context: Annotated[Context, TaskiqDepends()],
) -> AsyncGenerator[AsyncSession, None]:
    """Yield an AsyncSession per task; roll back on error and always close."""
    session_factory = getattr(context.state, "session_factory", None) or database.AsyncSessionLocal
    session: AsyncSession = session_factory()
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def get_task_redis(
    context: Annotated[Context, TaskiqDepends()],
) -> AsyncGenerator[Redis, None]:
    """Yield the worker's shared Redis client, or a short-lived fallback client."""
    shared: Redis | None = getattr(context.state, "redis", None)
    if shared is not None:
        yield shared
        return
    client = build_redis_client(settings.REDIS_URL)
    try:
        yield client
    finally:
        await client.aclose()
