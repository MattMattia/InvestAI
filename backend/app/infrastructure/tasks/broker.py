"""
Taskiq + Redis Streams broker with JSON result backend, per-process heartbeat and lifecycle
hooks (L-04 D4/D12, L-05 T-1.2.6).

Run the worker with:
``taskiq worker app.infrastructure.tasks.broker:broker app.infrastructure.tasks.market_tasks``
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

from taskiq import AsyncBroker, InMemoryBroker, TaskiqEvents, TaskiqState
from taskiq.serializers import JSONSerializer
from taskiq_redis import RedisAsyncResultBackend, RedisStreamBroker

from app.core import database
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.telemetry import (
    configure_telemetry,
    instrument_redis,
    instrument_sqlalchemy_engine,
    shutdown_telemetry,
)
from app.infrastructure.cache.redis_market_state import build_redis_client
from app.infrastructure.tasks.telemetry_middleware import OtelTaskiqMiddleware

logger = logging.getLogger("investai.tasks.broker")

STREAM_MAXLEN = 10_000
RESULT_EX_TIME_SECONDS = 3600
RESULT_KEY_PREFIX = "investai:taskiq:result"

HEARTBEAT_INTERVAL_SECONDS = 10
# Inside the worker container tmpfs; read by app.infrastructure.tasks.healthcheck.
HEARTBEAT_DIR = Path("/tmp/taskiq_heartbeats")  # noqa: S108


def worker_heartbeat_path(pid: int | None = None, directory: Path | None = None) -> Path:
    """Return the per-process heartbeat file path ``worker-{pid}.hb``."""
    target_pid = os.getpid() if pid is None else pid
    base_dir = HEARTBEAT_DIR if directory is None else directory
    return base_dir / f"worker-{target_pid}.hb"


def build_broker(redis_url: str, *, testing: bool = False) -> AsyncBroker:
    """Bounded Redis Streams broker + JSON result backend (never pickle), or in-memory."""
    otel_middleware = OtelTaskiqMiddleware()
    if testing:
        return InMemoryBroker().with_middlewares(otel_middleware)
    serializer = JSONSerializer()
    result_backend = RedisAsyncResultBackend(
        redis_url=redis_url,
        result_ex_time=RESULT_EX_TIME_SECONDS,
        serializer=serializer,
        prefix_str=RESULT_KEY_PREFIX,
    )
    return (
        RedisStreamBroker(
            url=redis_url,
            queue_name="investai:tasks",
            consumer_group_name="investai-workers",
            maxlen=STREAM_MAXLEN,
        )
        .with_serializer(serializer)
        .with_result_backend(result_backend)
        .with_middlewares(otel_middleware)
    )


async def run_heartbeat(path: Path, interval_s: float = HEARTBEAT_INTERVAL_SECONDS) -> None:
    """
    Refresh ``path`` forever on the running event loop (L-04 D12, L-05 T-1.2.6).

    Must share the loop it watches so a blocked worker stops refreshing its file.
    Logs OSError warnings without aborting the loop.
    """
    while True:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as exc:
            logger.warning("taskiq_heartbeat_touch_failed path=%s error=%s", path, exc)
        await asyncio.sleep(interval_s)


def register_worker_hooks(
    target_broker: AsyncBroker,
    *,
    heartbeat_dir: Path | None = None,
    create_redis: bool = True,
) -> None:
    """Register WORKER_STARTUP and WORKER_SHUTDOWN hooks on ``target_broker``."""

    @target_broker.on_event(TaskiqEvents.WORKER_STARTUP)
    async def _on_worker_startup(state: TaskiqState) -> None:
        configure_logging("investai-worker")
        configure_telemetry("investai-worker")
        instrument_sqlalchemy_engine(database.async_engine)
        instrument_redis()
        # Reuse the process-wide SQLAlchemy engine and session factory (L-04, I5).
        state.session_factory = database.AsyncSessionLocal
        if create_redis and not isinstance(target_broker, InMemoryBroker):
            state.redis = build_redis_client(settings.REDIS_URL)
        hb_dir = HEARTBEAT_DIR if heartbeat_dir is None else heartbeat_dir
        hb_path = worker_heartbeat_path(os.getpid(), hb_dir)
        state.heartbeat_path = hb_path
        state.heartbeat = asyncio.create_task(run_heartbeat(hb_path))

    @target_broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
    async def _on_worker_shutdown(state: TaskiqState) -> None:
        heartbeat = getattr(state, "heartbeat", None)
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        hb_path = getattr(state, "heartbeat_path", None)
        if hb_path is not None:
            hb_path.unlink(missing_ok=True)
        redis_client = getattr(state, "redis", None)
        if redis_client is not None:
            await redis_client.aclose()
        await database.async_engine.dispose()
        await shutdown_telemetry()


broker = build_broker(settings.REDIS_URL)
register_worker_hooks(broker)
