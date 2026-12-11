"""
Minimal Taskiq bootstrap (L-04, D4): one broker, no tasks and no result backend.

Run the worker with ``taskiq worker app.infrastructure.tasks.broker:broker``. L-05 adds the
result backend, database sessions and the scheduler.
"""

import asyncio
import contextlib
from pathlib import Path

from taskiq import AsyncBroker, InMemoryBroker, TaskiqEvents, TaskiqState
from taskiq.serializers import JSONSerializer
from taskiq_redis import RedisStreamBroker

from app.core.config import settings

HEARTBEAT_INTERVAL_SECONDS = 10
# Inside the worker container only; read by app.infrastructure.tasks.healthcheck.
HEARTBEAT_PATH = Path("/tmp/taskiq_worker_heartbeat")  # noqa: S108


def build_broker(redis_url: str, *, testing: bool = False) -> AsyncBroker:
    """Redis Streams broker with JSON serialization (never pickle), or in-memory for tests."""
    if testing:
        return InMemoryBroker()
    return RedisStreamBroker(
        url=redis_url,
        queue_name="investai:tasks",
        consumer_group_name="investai-workers",
    ).with_serializer(JSONSerializer())


async def run_heartbeat(path: Path, interval_s: float = HEARTBEAT_INTERVAL_SECONDS) -> None:
    """
    Refresh ``path`` forever on the running event loop (L-04, D12).

    It must share the loop it watches: a blocked worker stops refreshing the file.
    """
    while True:
        path.touch()
        await asyncio.sleep(interval_s)


broker = build_broker(settings.REDIS_URL)


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def _start_heartbeat(state: TaskiqState) -> None:
    state.heartbeat = asyncio.create_task(run_heartbeat(HEARTBEAT_PATH))


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def _stop_heartbeat(state: TaskiqState) -> None:
    state.heartbeat.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await state.heartbeat
    HEARTBEAT_PATH.unlink(missing_ok=True)
