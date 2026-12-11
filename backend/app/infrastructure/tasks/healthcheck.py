"""
Container health probe for the Taskiq worker (L-04, D12).

``python -m app.infrastructure.tasks.healthcheck`` exits 0 only when the heartbeat file is
fresh and Redis answers PING.
"""

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from redis.asyncio import Redis

from app.core.config import settings
from app.infrastructure.tasks.broker import HEARTBEAT_INTERVAL_SECONDS, HEARTBEAT_PATH

logger = logging.getLogger("investai.tasks.healthcheck")

STALE_AFTER_INTERVALS = 3


async def check_worker_health(
    heartbeat_path: Path,
    ping: Callable[[], Awaitable[object]],
    *,
    now: Callable[[], float] = time.time,
    interval_s: float = HEARTBEAT_INTERVAL_SECONDS,
    ping_timeout_s: float = 1.5,
) -> int:
    """Return the probe exit code: 0 healthy, 1 unhealthy."""
    try:
        age_s = now() - heartbeat_path.stat().st_mtime
    except OSError as exc:
        logger.error("Worker heartbeat is unavailable: %s", exc)
        return 1
    if age_s > STALE_AFTER_INTERVALS * interval_s:
        logger.error("Worker heartbeat is stale: %.1f s old", age_s)
        return 1
    try:
        await asyncio.wait_for(ping(), timeout=ping_timeout_s)
    except Exception as exc:  # any failure to reach Redis means unhealthy
        logger.error("Redis ping failed: %s", type(exc).__name__)
        return 1
    return 0


async def _probe() -> int:
    client = Redis.from_url(settings.REDIS_URL)
    try:
        return await check_worker_health(HEARTBEAT_PATH, client.ping)
    finally:
        await client.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_probe()))


if __name__ == "__main__":
    main()
