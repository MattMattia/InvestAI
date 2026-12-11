"""
Unit tests for the minimal Taskiq bootstrap: broker factory, worker heartbeat and health probe
(L-04, D4/D12). No socket is opened.
"""

import asyncio
import os
from pathlib import Path

import pytest
from app.infrastructure.tasks import broker as broker_module
from app.infrastructure.tasks.broker import build_broker, run_heartbeat
from app.infrastructure.tasks.healthcheck import check_worker_health
from taskiq import InMemoryBroker
from taskiq.serializers import JSONSerializer
from taskiq_redis import RedisStreamBroker

pytestmark = pytest.mark.unit

REDIS_URL = "redis://localhost:6379/0"
NOW = 1_000_000.0


@pytest.fixture
def test_broker():
    return build_broker(REDIS_URL, testing=True)


def _heartbeat_file(tmp_path: Path, age_s: float) -> Path:
    path = tmp_path / "heartbeat"
    path.touch()
    os.utime(path, (NOW - age_s, NOW - age_s))
    return path


async def _ping_ok() -> bool:
    return True


def test_testing_broker_is_in_memory(test_broker):
    assert isinstance(test_broker, InMemoryBroker)


def test_production_broker_uses_redis_streams_with_json_serializer():
    built = build_broker(REDIS_URL, testing=False)

    assert isinstance(built, RedisStreamBroker)
    assert isinstance(built.serializer, JSONSerializer)
    assert built.queue_name == "investai:tasks"
    assert built.consumer_group_name == "investai-workers"


def test_broker_module_has_no_test_switches():
    source = Path(broker_module.__file__).read_text(encoding="utf-8")

    assert "PYTEST_CURRENT_TEST" not in source
    assert '"TESTING"' not in source


async def test_heartbeat_renews_the_file_on_every_interval(tmp_path: Path):
    path = tmp_path / "heartbeat"
    task = asyncio.create_task(run_heartbeat(path, interval_s=0.02))
    try:
        await asyncio.sleep(0.01)
        for _ in range(2):
            os.utime(path, (0, 0))
            await asyncio.sleep(0.08)
            assert path.stat().st_mtime > 0
    finally:
        task.cancel()


async def test_healthy_worker_returns_zero(tmp_path: Path):
    path = _heartbeat_file(tmp_path, age_s=5)

    assert await check_worker_health(path, _ping_ok, now=lambda: NOW, interval_s=10) == 0


async def test_missing_heartbeat_is_unhealthy(tmp_path: Path):
    path = tmp_path / "absent"

    assert await check_worker_health(path, _ping_ok, now=lambda: NOW, interval_s=10) == 1


async def test_stale_heartbeat_is_unhealthy(tmp_path: Path):
    path = _heartbeat_file(tmp_path, age_s=31)

    assert await check_worker_health(path, _ping_ok, now=lambda: NOW, interval_s=10) == 1


async def test_failing_ping_is_unhealthy(tmp_path: Path):
    async def _ping_error() -> bool:
        raise ConnectionError("redis is down")

    path = _heartbeat_file(tmp_path, age_s=1)

    assert await check_worker_health(path, _ping_error, now=lambda: NOW, interval_s=10) == 1


async def test_slow_ping_is_unhealthy(tmp_path: Path):
    async def _ping_slow() -> bool:
        await asyncio.sleep(1)
        return True

    path = _heartbeat_file(tmp_path, age_s=1)

    result = await check_worker_health(
        path, _ping_slow, now=lambda: NOW, interval_s=10, ping_timeout_s=0.05
    )

    assert result == 1
