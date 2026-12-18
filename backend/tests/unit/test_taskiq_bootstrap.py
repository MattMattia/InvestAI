"""
Unit tests for Taskiq + Redis broker, worker hooks, per-PID heartbeat healthcheck,
AsyncSession DI, scheduler source and Redis idempotency (L-04 D4/D12, L-05 T-1.2.6).
No network socket is opened.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import AsyncMock

import pytest
from app.core import database
from app.infrastructure.cache.redis_market_state import SNAPSHOT_KEY
from app.infrastructure.tasks import broker as broker_module
from app.infrastructure.tasks.broker import (
    HEARTBEAT_INTERVAL_SECONDS,
    RESULT_EX_TIME_SECONDS,
    RESULT_KEY_PREFIX,
    STREAM_MAXLEN,
    build_broker,
    register_worker_hooks,
    run_heartbeat,
    worker_heartbeat_path,
)
from app.infrastructure.tasks.dependencies import get_task_db_session, get_task_redis
from app.infrastructure.tasks.healthcheck import check_worker_health
from app.infrastructure.tasks.idempotency import (
    CLAIM_TTL_SECONDS,
    DONE_TTL_SECONDS,
    IdempotencyClaim,
    acquire_idempotency_key,
    idempotency_key,
    mark_idempotency_done,
    release_idempotency_claim,
)
from app.infrastructure.tasks.market_tasks import persist_cached_market_prices
from app.infrastructure.tasks.scheduler import scheduler
from fakeredis.aioredis import FakeRedis
from redis.exceptions import ConnectionError as RedisConnectionError
from taskiq import Context, InMemoryBroker, TaskiqDepends
from taskiq.schedule_sources import LabelScheduleSource
from taskiq.serializers import JSONSerializer
from taskiq_redis import RedisAsyncResultBackend, RedisStreamBroker

pytestmark = pytest.mark.unit

REDIS_URL = "redis://127.0.0.1:6379/0"
NOW = 1_000_000.0


@pytest.fixture
def test_broker() -> InMemoryBroker:
    return build_broker(REDIS_URL, testing=True)  # type: ignore[return-value]


def _heartbeat_file(directory: Path, pid: int, age_s: float) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"worker-{pid}.hb"
    path.touch()
    os.utime(path, (NOW - age_s, NOW - age_s))
    return path


async def _ping_ok() -> bool:
    return True


def test_testing_broker_is_in_memory(test_broker: InMemoryBroker) -> None:
    assert isinstance(test_broker, InMemoryBroker)


def test_production_broker_uses_redis_streams_maxlen_json_and_result_backend() -> None:
    built = build_broker(REDIS_URL, testing=False)

    assert isinstance(built, RedisStreamBroker)
    assert isinstance(built.serializer, JSONSerializer)
    assert built.queue_name == "investai:tasks"
    assert built.consumer_group_name == "investai-workers"
    assert built.maxlen == STREAM_MAXLEN == 10_000

    backend = built.result_backend
    assert isinstance(backend, RedisAsyncResultBackend)
    assert isinstance(backend.serializer, JSONSerializer)
    assert backend.result_ex_time == RESULT_EX_TIME_SECONDS == 3600
    assert backend.prefix_str == RESULT_KEY_PREFIX == "investai:taskiq:result"


def test_broker_module_has_no_test_switches() -> None:
    source = Path(broker_module.__file__).read_text(encoding="utf-8")

    assert "PYTEST_CURRENT_TEST" not in source
    assert '"TESTING"' not in source


async def test_worker_startup_and_shutdown_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_engine = AsyncMock()
    fake_factory = object()
    monkeypatch.setattr(database, "async_engine", fake_engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", fake_factory)

    sibling = tmp_path / "worker-999999.hb"
    sibling.touch()

    b = InMemoryBroker()
    b.is_worker_process = True
    register_worker_hooks(b, heartbeat_dir=tmp_path, create_redis=False)

    await b.startup()
    await asyncio.sleep(0.05)

    own_hb = worker_heartbeat_path(os.getpid(), tmp_path)
    assert b.state.session_factory is fake_factory
    assert own_hb.exists()
    assert not b.state.heartbeat.done()

    await b.shutdown()

    assert b.state.heartbeat.done()
    assert not own_hb.exists()
    assert sibling.exists()
    fake_engine.dispose.assert_awaited_once()


async def test_heartbeat_renews_the_file_on_every_interval(tmp_path: Path) -> None:
    path = tmp_path / "worker-1.hb"
    task = asyncio.create_task(run_heartbeat(path, interval_s=0.02))
    try:
        await asyncio.sleep(0.02)
        for _ in range(2):
            os.utime(path, (0, 0))
            await asyncio.sleep(0.08)
            assert path.stat().st_mtime > 0
    finally:
        task.cancel()


async def test_heartbeat_logs_oserror_and_keeps_looping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "worker-1.hb"
    real_touch = Path.touch
    calls = 0

    def _flaky_touch(self: Path, *args, **kwargs) -> None:
        nonlocal calls
        if self == path:
            calls += 1
            if calls == 1:
                raise OSError("disk full")
        real_touch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", _flaky_touch)

    with caplog.at_level(logging.WARNING, logger="investai.tasks.broker"):
        task = asyncio.create_task(run_heartbeat(path, interval_s=0.02))
        try:
            await asyncio.sleep(0.1)
        finally:
            task.cancel()

    assert calls >= 2
    assert path.exists()
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)


async def test_healthy_worker_returns_zero(tmp_path: Path) -> None:
    _heartbeat_file(tmp_path, pid=101, age_s=5)

    result = await check_worker_health(
        tmp_path,
        _ping_ok,
        expected_workers=1,
        is_pid_alive=lambda pid: pid == 101,
        now=lambda: NOW,
        interval_s=HEARTBEAT_INTERVAL_SECONDS,
    )
    assert result == 0


async def test_missing_or_empty_heartbeat_dir_is_unhealthy(tmp_path: Path) -> None:
    absent = tmp_path / "absent"
    empty = tmp_path / "empty"
    empty.mkdir()

    assert await check_worker_health(absent, _ping_ok, now=lambda: NOW, interval_s=10) == 1
    assert await check_worker_health(empty, _ping_ok, now=lambda: NOW, interval_s=10) == 1


async def test_stale_sibling_worker_makes_healthcheck_fail(tmp_path: Path) -> None:
    _heartbeat_file(tmp_path, pid=101, age_s=2)
    _heartbeat_file(tmp_path, pid=102, age_s=31)

    result = await check_worker_health(
        tmp_path,
        _ping_ok,
        expected_workers=2,
        is_pid_alive=lambda pid: pid in {101, 102},
        now=lambda: NOW,
        interval_s=10,
    )
    assert result == 1


async def test_dead_pid_heartbeat_is_cleaned_and_checked_against_expected(tmp_path: Path) -> None:
    alive_hb = _heartbeat_file(tmp_path, pid=101, age_s=2)
    dead_hb = _heartbeat_file(tmp_path, pid=102, age_s=2)

    ok_one = await check_worker_health(
        tmp_path,
        _ping_ok,
        expected_workers=1,
        is_pid_alive=lambda pid: pid == 101,
        now=lambda: NOW,
        interval_s=10,
    )
    assert ok_one == 0
    assert alive_hb.exists()
    assert not dead_hb.exists()

    _heartbeat_file(tmp_path, pid=102, age_s=2)
    fail_two = await check_worker_health(
        tmp_path,
        _ping_ok,
        expected_workers=2,
        is_pid_alive=lambda pid: pid == 101,
        now=lambda: NOW,
        interval_s=10,
    )
    assert fail_two == 1


async def test_failing_ping_is_unhealthy(tmp_path: Path) -> None:
    async def _ping_error() -> bool:
        raise ConnectionError("redis is down")

    _heartbeat_file(tmp_path, pid=101, age_s=1)

    result = await check_worker_health(
        tmp_path,
        _ping_error,
        is_pid_alive=lambda _pid: True,
        now=lambda: NOW,
        interval_s=10,
    )
    assert result == 1


async def test_slow_ping_is_unhealthy(tmp_path: Path) -> None:
    async def _ping_slow() -> bool:
        await asyncio.sleep(1)
        return True

    _heartbeat_file(tmp_path, pid=101, age_s=1)

    result = await check_worker_health(
        tmp_path,
        _ping_slow,
        is_pid_alive=lambda _pid: True,
        now=lambda: NOW,
        interval_s=10,
        ping_timeout_s=0.05,
    )
    assert result == 1


async def test_label_schedule_source_registers_periodic_tasks_and_market_task_has_no_schedule() -> (
    None
):
    b = InMemoryBroker()

    @b.task(schedule=[{"cron": "*/5 * * * *"}])
    async def periodic_ping() -> str:
        return "pong"

    source = LabelScheduleSource(b)
    await source.startup()
    schedules = await source.get_schedules()

    assert len(schedules) == 1
    assert schedules[0].cron == "*/5 * * * *"
    assert schedules[0].task_name.endswith("periodic_ping")

    assert any(isinstance(src, LabelScheduleSource) for src in scheduler.sources)
    assert persist_cached_market_prices.labels.get("timeout") == 60
    assert "schedule" not in persist_cached_market_prices.labels


async def test_get_task_db_session_closes_rolls_back_and_supports_overrides() -> None:
    events: list[str] = []

    class _FakeSession:
        async def rollback(self) -> None:
            events.append("rollback")

        async def close(self) -> None:
            events.append("close")

    def _fake_factory() -> _FakeSession:
        events.append("open")
        return _FakeSession()

    b = InMemoryBroker()
    b.state.session_factory = _fake_factory

    @b.task
    async def ok_task(
        session: Annotated[Any, TaskiqDepends(get_task_db_session)],
        context: Annotated[Context, TaskiqDepends()],
    ) -> str:
        assert context.message.task_id
        return "override" if session == "fake" else "ok"

    @b.task
    async def fail_task(
        session: Annotated[Any, TaskiqDepends(get_task_db_session)],
    ) -> None:
        assert isinstance(session, _FakeSession)
        raise RuntimeError("boom")

    res_ok = await (await ok_task.kiq()).wait_result()
    assert not res_ok.is_err
    assert res_ok.return_value == "ok"
    assert events == ["open", "close"]

    events.clear()
    res_fail = await (await fail_task.kiq()).wait_result()
    assert res_fail.is_err
    assert events == ["open", "rollback", "close"]

    events.clear()

    async def _override_session() -> AsyncGenerator[str, None]:
        events.append("override_open")
        try:
            yield "fake"
        finally:
            events.append("override_close")

    b.dependency_overrides[get_task_db_session] = _override_session
    res_override = await (await ok_task.kiq()).wait_result()
    assert not res_override.is_err
    assert res_override.return_value == "override"
    assert events == ["override_open", "override_close"]


async def test_idempotency_claim_done_compare_and_delete_and_redis_outage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeRedis()
    try:
        key = idempotency_key("persist_cached_market_prices", "2026-12-18T12:00:00+00:00")
        c1 = await acquire_idempotency_key(
            client,
            task_name="persist_cached_market_prices",
            key="2026-12-18T12:00:00+00:00",
            task_id="t-1",
        )
        assert c1.acquired is True
        assert c1.degraded is False
        assert c1.key == key
        assert await client.get(key) == b"running:t-1"
        ttl = await client.ttl(key)
        assert 0 < ttl <= CLAIM_TTL_SECONDS == 120

        # Concurrent claim fails
        c2 = await acquire_idempotency_key(
            client,
            task_name="persist_cached_market_prices",
            key="2026-12-18T12:00:00+00:00",
            task_id="t-2",
        )
        assert c2.acquired is False

        # Wrong owner cannot release claim
        wrong = IdempotencyClaim(acquired=True, key=key, claim_value="running:t-2")
        assert await release_idempotency_claim(client, wrong) is False
        assert await client.get(key) == b"running:t-1"

        # Matching owner releases claim
        assert await release_idempotency_claim(client, c1) is True
        assert await client.get(key) is None

        # Re-claim and mark done
        c3 = await acquire_idempotency_key(
            client,
            task_name="persist_cached_market_prices",
            key="2026-12-18T12:00:00+00:00",
            task_id="t-3",
        )
        assert c3.acquired is True
        assert await mark_idempotency_done(client, c3) is True
        assert await client.get(key) == b"done"
        done_ttl = await client.ttl(key)
        assert CLAIM_TTL_SECONDS < done_ttl <= DONE_TTL_SECONDS == 900

        c4 = await acquire_idempotency_key(
            client,
            task_name="persist_cached_market_prices",
            key="2026-12-18T12:00:00+00:00",
            task_id="t-4",
        )
        assert c4.acquired is False
    finally:
        await client.aclose()

    # Redis outage degrades gracefully with WARNING
    broken = AsyncMock()
    broken.set.side_effect = RedisConnectionError("redis down")
    broken.eval.side_effect = RedisConnectionError("redis down")
    with caplog.at_level(logging.WARNING, logger="investai.tasks.idempotency"):
        degraded = await acquire_idempotency_key(
            broken,
            task_name="persist_cached_market_prices",
            key="snap-outage",
            task_id="t-outage",
        )
        assert degraded.acquired is True
        assert degraded.degraded is True
        assert await mark_idempotency_done(broken, degraded) is False
        assert await release_idempotency_claim(broken, degraded) is False
    assert len(caplog.records) >= 3


async def test_market_task_warns_when_the_snapshot_is_unreadable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeRedis()
    b = InMemoryBroker()

    async def _override_redis() -> AsyncGenerator[FakeRedis, None]:
        yield client

    async def _override_session() -> AsyncGenerator[object, None]:
        yield object()

    b.dependency_overrides[get_task_redis] = _override_redis
    b.dependency_overrides[get_task_db_session] = _override_session
    task = b.register_task(persist_cached_market_prices.original_func)
    try:
        await client.set(SNAPSHOT_KEY, b"{not-json")
        with caplog.at_level(logging.WARNING, logger="investai.tasks.market"):
            result = await (await task.kiq()).wait_result()
    finally:
        await client.aclose()

    assert result.return_value == 0
    assert any("market_task_snapshot_unreadable" in rec.getMessage() for rec in caplog.records)
