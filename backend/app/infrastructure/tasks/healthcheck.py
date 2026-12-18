"""
Container health probe for the Taskiq worker (L-04 D12, L-05 T-1.2.6).

``python -m app.infrastructure.tasks.healthcheck`` exits 0 only when Redis answers PING,
dead worker heartbeat files have been cleaned up, no live worker heartbeat is stale, and
at least ``TASKIQ_WORKERS`` live worker processes have fresh heartbeats.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from redis.asyncio import Redis

from app.core.config import settings
from app.infrastructure.tasks.broker import HEARTBEAT_DIR, HEARTBEAT_INTERVAL_SECONDS

logger = logging.getLogger("investai.tasks.healthcheck")

STALE_AFTER_INTERVALS = 3
_HEARTBEAT_NAME_RE = re.compile(r"^worker-(\d+)\.hb$")


def _pid_is_alive(pid: int) -> bool:
    """Return True if ``pid`` still exists under Linux ``/proc``."""
    return Path(f"/proc/{pid}").exists()


async def check_worker_health(
    heartbeat_dir: Path,
    ping: Callable[[], Awaitable[object]],
    *,
    expected_workers: int = 1,
    is_pid_alive: Callable[[int], bool] = _pid_is_alive,
    now: Callable[[], float] = time.time,
    interval_s: float = HEARTBEAT_INTERVAL_SECONDS,
    ping_timeout_s: float = 1.5,
) -> int:
    """Return the probe exit code: 0 healthy, 1 unhealthy."""
    try:
        await asyncio.wait_for(ping(), timeout=ping_timeout_s)
    except Exception as exc:  # any failure to reach Redis means unhealthy
        logger.error("Redis ping failed: %s", type(exc).__name__)
        return 1

    if not heartbeat_dir.is_dir():
        logger.error("Worker heartbeat directory is unavailable: %s", heartbeat_dir)
        return 1

    alive_fresh = 0
    for path in sorted(heartbeat_dir.glob("worker-*.hb")):
        match = _HEARTBEAT_NAME_RE.match(path.name)
        if match is None:
            continue
        pid = int(match.group(1))
        if not is_pid_alive(pid):
            path.unlink(missing_ok=True)
            logger.info("Removed stale heartbeat for dead worker pid=%d", pid)
            continue
        try:
            age_s = now() - path.stat().st_mtime
        except OSError as exc:
            logger.error("Worker heartbeat is unavailable for pid=%d: %s", pid, exc)
            return 1
        if age_s > STALE_AFTER_INTERVALS * interval_s:
            logger.error("Worker heartbeat is stale for pid=%d: %.1f s old", pid, age_s)
            return 1
        alive_fresh += 1

    if alive_fresh < expected_workers:
        logger.error(
            "Insufficient live Taskiq workers: alive=%d expected=%d",
            alive_fresh,
            expected_workers,
        )
        return 1
    return 0


async def _probe() -> int:
    expected = max(1, int(os.environ.get("TASKIQ_WORKERS", "1")))
    client = Redis.from_url(settings.REDIS_URL)
    try:
        return await check_worker_health(
            HEARTBEAT_DIR,
            client.ping,
            expected_workers=expected,
        )
    finally:
        await client.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_probe()))


if __name__ == "__main__":
    main()
