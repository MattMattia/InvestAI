"""
Unit tests for OpenTelemetry tracing, structured JSON logging with DLP redaction,
and Taskiq trace propagation (L-06, T-1.2.8).
All tests run offline using InMemorySpanExporter, InMemoryBroker, SQLite, and fakeredis.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from app import main as main_module
from app.api.middleware.trace import get_current_request_id, request_id_ctx
from app.api.v1.endpoints.ws_market import WS_MARKET_PATH, MarketSocketSession
from app.core import database
from app.core.config import Settings
from app.core.logging import (
    StructuredJsonFormatter,
    TraceContextFilter,
    configure_logging,
    redact_sensitive,
)
from app.core.security import create_access_token
from app.core.telemetry import (
    _ExporterCooldownFilter,
    _reset_telemetry_for_tests,
    configure_telemetry,
    instrument_fastapi_app,
    instrument_redis,
    instrument_sqlalchemy_engine,
    redact_redis_request,
    shutdown_telemetry,
)
from app.infrastructure.cache.redis_market_state import (
    InMemoryMarketStateStore,
    RedisMarketStateStore,
)
from app.infrastructure.realtime.ws_market_hub import MarketWebSocketHub
from app.infrastructure.tasks.broker import build_broker
from app.infrastructure.tasks.telemetry_middleware import OtelTaskiqMiddleware
from app.models.user import UserModel
from app.schemas.user import UserRole
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from taskiq import InMemoryBroker

from tests.unit.ws_asgi_client import AsgiWebSocket

pytestmark = pytest.mark.unit

FAKE_SECRET_JWT = create_access_token(
    subject="00000000-0000-0000-0000-000000000042",
    role=UserRole.VIEWER,
    expires_delta=None,
)
JWT_PATTERN = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
HEX32_PATTERN = re.compile(r"^[0-9a-f]{32}$")
SNAPSHOT_CANARY = "SECRET_SNAPSHOT_CANARY_PAYLOAD"
LOCK_TOKEN_CANARY = "LOCK_TOKEN_CANARY_999"
REDIS_PASSWORD_CANARY = "REDIS_PASS_CANARY_XYZ"


def _all_span_values(spans: list[Any]) -> list[str]:
    values: list[str] = []
    for span in spans:
        values.append(span.name)
        for k, v in (span.attributes or {}).items():
            values.append(str(k))
            values.append(str(v))
        for event in span.events or []:
            values.append(event.name)
            for k, v in (event.attributes or {}).items():
                values.append(str(k))
                values.append(str(v))
    return values


@pytest.fixture
def otel_exporter() -> Generator[InMemorySpanExporter, None, None]:
    _reset_telemetry_for_tests()
    exporter = InMemorySpanExporter()
    provider = configure_telemetry("investai-test", exporter_mode="none", sampler_ratio=1.0)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrument_fastapi_app(main_module.app)
    yield exporter
    exporter.clear()
    _reset_telemetry_for_tests()


@pytest.mark.asyncio
async def test_fastapi_span_headers_cors_and_exclusions(
    otel_exporter: InMemorySpanExporter,
    async_client: httpx.AsyncClient,
) -> None:
    response = await async_client.get(
        "/api/v1/market/freshness",
        headers={
            "X-Request-ID": "req-otel-001",
            "Authorization": f"Bearer {FAKE_SECRET_JWT}",
        },
    )
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req-otel-001"
    trace_id_hdr = response.headers["X-Trace-ID"]
    assert HEX32_PATTERN.match(trace_id_hdr)

    # Check CORS expose_headers includes X-Trace-ID (emitted on actual CORS requests, not OPTIONS)
    cors_resp = await async_client.get(
        "/api/v1/market/freshness",
        headers={"Origin": "http://localhost:5173"},
    )
    exposed = [
        h.strip().lower()
        for h in cors_resp.headers.get("access-control-expose-headers", "").split(",")
    ]
    assert "x-trace-id" in exposed

    spans = otel_exporter.get_finished_spans()
    server_spans = [s for s in spans if s.kind == SpanKind.SERVER]
    assert any(s.attributes.get("investai.request_id") == "req-otel-001" for s in server_spans)
    assert any(f"{s.context.trace_id:032x}" == trace_id_hdr for s in server_spans)

    # Ensure Authorization header and JWT never appear in any span attribute
    blob = "\n".join(_all_span_values(list(spans)))
    assert "authorization" not in blob.lower()
    assert FAKE_SECRET_JWT not in blob
    assert not JWT_PATTERN.search(blob)

    # Excluded endpoints must produce zero ASGI SERVER spans
    otel_exporter.clear()
    for excluded_path in ("/metrics", "/health", "/health/liveness", "/health/readiness"):
        await async_client.get(excluded_path)
    excluded_spans = [s for s in otel_exporter.get_finished_spans() if s.kind == SpanKind.SERVER]
    assert excluded_spans == [], (
        f"Unexpected spans for excluded paths: {[s.name for s in excluded_spans]}"
    )


@pytest.mark.asyncio
async def test_ws_market_excluded_and_emits_manual_ws_auth_span(
    otel_exporter: InMemorySpanExporter,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    user = UserModel(
        email="ws-otel@example.com",
        hashed_password="hashed-password",
        full_name="WS OTel User",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    token = create_access_token(subject=str(user.id), role=user.role)

    store = InMemoryMarketStateStore()
    hub = MarketWebSocketHub(store)
    main_module.app.state.market_ws_hub = hub
    ws = AsgiWebSocket(main_module.app, path=WS_MARKET_PATH, origin=None)
    try:
        await ws.connect()
        await ws.authenticate(token)
        ack = await ws.receive_json()
        assert ack["type"] == "auth.ok"
        await ws.send_json({"type": "pong"})
        await ws.disconnect()
    finally:
        main_module.app.state.market_ws_hub = None

    spans = list(otel_exporter.get_finished_spans())
    # No ASGI /ws/market server/send/receive spans
    assert not any(WS_MARKET_PATH in s.name for s in spans)
    assert not any("websocket" in s.name.lower() for s in spans)

    auth_spans = [s for s in spans if s.name == "ws.auth"]
    assert len(auth_spans) == 1
    attrs = auth_spans[0].attributes or {}
    assert attrs.get("investai.ws.conn_id")
    assert attrs.get("enduser.id") == str(user.id)
    assert attrs.get("investai.ws.outcome") == "ok"

    # Zero tokens or snapshot payloads anywhere
    blob = "\n".join(_all_span_values(spans))
    assert token not in blob
    assert "authorization" not in blob.lower()
    assert not JWT_PATTERN.search(blob)


@pytest.mark.asyncio
async def test_taskiq_middleware_propagates_trace_and_cleans_up_on_success_and_error(
    otel_exporter: InMemorySpanExporter,
) -> None:
    broker = build_broker("redis://127.0.0.1:6379/0", testing=True)
    assert isinstance(broker, InMemoryBroker)
    otel_mw = next(m for m in broker.middlewares if isinstance(m, OtelTaskiqMiddleware))

    observed_inside: dict[str, str] = {}

    @broker.task
    async def ok_task(secret_arg: str) -> str:
        observed_inside["request_id"] = get_current_request_id()
        span = trace.get_current_span()
        observed_inside["trace_id"] = f"{span.get_span_context().trace_id:032x}"
        return f"done:{len(secret_arg)}"

    @broker.task
    async def failing_task(secret_arg: str) -> None:
        raise ValueError(f"boom {secret_arg}")

    tracer = trace.get_tracer("test.http")
    req_token = request_id_ctx.set("req-http-to-task-123")
    try:
        with tracer.start_as_current_span("HTTP GET /enqueue", kind=SpanKind.SERVER) as http_span:
            http_trace_id = f"{http_span.get_span_context().trace_id:032x}"
            task_res = await ok_task.kiq("TOP_SECRET_ARG_VALUE")
            await task_res.wait_result(timeout=5)
    finally:
        request_id_ctx.reset(req_token)

    assert observed_inside["request_id"] == "req-http-to-task-123"
    assert observed_inside["trace_id"] == http_trace_id
    assert otel_mw._active == {}
    assert get_current_request_id() == ""

    spans = list(otel_exporter.get_finished_spans())
    producer = next(
        s for s in spans if s.name.startswith("taskiq.send ") and s.kind == SpanKind.PRODUCER
    )
    consumer = next(
        s for s in spans if s.name.startswith("taskiq.execute ") and s.kind == SpanKind.CONSUMER
    )
    assert f"{producer.context.trace_id:032x}" == http_trace_id
    assert f"{consumer.context.trace_id:032x}" == http_trace_id
    assert consumer.parent is not None
    assert consumer.parent.span_id == producer.context.span_id
    assert consumer.attributes.get("investai.request_id") == "req-http-to-task-123"

    # Failing task: ERROR status, _active cleaned, request_id_ctx reset, no arg leak
    otel_exporter.clear()
    req_token = request_id_ctx.set("req-fail-456")
    try:
        with tracer.start_as_current_span("HTTP GET /fail", kind=SpanKind.SERVER):
            fail_res = await failing_task.kiq("TOP_SECRET_FAIL_ARG")
            result = await fail_res.wait_result(timeout=5)
            assert result.is_err
    finally:
        request_id_ctx.reset(req_token)

    assert otel_mw._active == {}
    assert get_current_request_id() == ""
    err_spans = [
        s for s in otel_exporter.get_finished_spans() if s.name.startswith("taskiq.execute ")
    ]
    assert len(err_spans) == 1
    assert err_spans[0].status.status_code == StatusCode.ERROR
    err_blob = "\n".join(_all_span_values(err_spans))
    assert "TOP_SECRET_FAIL_ARG" not in err_blob

    # Task without incoming otel_traceparent (e.g. scheduler): root trace + generated request_id
    otel_exporter.clear()
    assert get_current_request_id() == ""
    observed_inside.clear()
    root_res = await ok_task.kiq("scheduler_payload")
    await root_res.wait_result(timeout=5)
    assert HEX32_PATTERN.match(observed_inside["trace_id"])
    assert observed_inside["request_id"] != ""
    assert otel_mw._active == {}
    assert get_current_request_id() == ""


def test_structured_json_logging_and_dlp_redaction(
    otel_exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert "[REDACTED]" in redact_sensitive(f"Authorization: Bearer {FAKE_SECRET_JWT}")
    assert FAKE_SECRET_JWT not in redact_sensitive(f"token={FAKE_SECRET_JWT}")
    assert "eyJ" not in redact_sensitive(f"ws auth bare jwt: {FAKE_SECRET_JWT}")
    assert "mysecret" not in redact_sensitive("header Bearer mysecret")

    formatter = StructuredJsonFormatter("investai-test")
    flt = TraceContextFilter()
    tracer = trace.get_tracer("test.logging")

    req_token = request_id_ctx.set("req-log-789")
    try:
        with tracer.start_as_current_span("log-span") as span:
            record = logging.LogRecord(
                name="investai.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="auth=%s bare=%s",
                args=(f"Bearer {FAKE_SECRET_JWT}", FAKE_SECRET_JWT),
                exc_info=None,
            )
            assert flt.filter(record) is True
            line = formatter.format(record)
            payload = json.loads(line)
            assert payload["timestamp"]
            assert payload["level"] == "INFO"
            assert payload["logger"] == "investai.test"
            assert payload["service"] == "investai-test"
            assert payload["request_id"] == "req-log-789"
            assert payload["trace_id"] == f"{span.get_span_context().trace_id:032x}"
            assert payload["span_id"] == f"{span.get_span_context().span_id:016x}"
            assert FAKE_SECRET_JWT not in payload["message"]
            assert "eyJ" not in payload["message"]
            assert "[REDACTED]" in payload["message"]
    finally:
        request_id_ctx.reset(req_token)

    # configure_logging preserves pytest caplog handler and redacts records emitted through logger
    configure_logging("investai-test")
    with caplog.at_level(logging.INFO, logger="investai.dlp.check"):
        logging.getLogger("investai.dlp.check").info("raw jwt %s", FAKE_SECRET_JWT)
    assert any("[REDACTED]" in rec.getMessage() for rec in caplog.records)
    assert all(FAKE_SECRET_JWT not in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_sqlalchemy_and_redis_child_spans_and_statement_redaction(
    otel_exporter: InMemorySpanExporter,
    test_engine: AsyncEngine,
) -> None:
    instrument_sqlalchemy_engine(test_engine)
    instrument_redis()

    server = FakeServer()
    redis_client = FakeRedis(server=server, decode_responses=True)
    tracer = trace.get_tracer("test.db")

    with tracer.start_as_current_span("parent-db-redis") as parent:
        parent_trace_id = f"{parent.get_span_context().trace_id:032x}"

        # SQLAlchemy (SQLite) query
        async with test_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

        # Redis commands: SET, GET, EVALSHA, pipeline
        await redis_client.set("investai:market:snapshot", SNAPSHOT_CANARY)
        await redis_client.get("investai:market:snapshot")
        sha = await redis_client.script_load(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then return 1 else return 0 end"
        )
        await redis_client.evalsha(sha, 1, "investai:market:lock", LOCK_TOKEN_CANARY)
        pipe = redis_client.pipeline(transaction=False)
        pipe.set("investai:pipe:key", SNAPSHOT_CANARY)
        pipe.get("investai:pipe:key")
        await pipe.execute()

    await redis_client.aclose()

    spans = list(otel_exporter.get_finished_spans())
    sqla_spans = [
        s for s in spans if (s.attributes or {}).get("db.system") in {"sqlite", "postgresql"}
    ]
    redis_spans = [s for s in spans if (s.attributes or {}).get("db.system") == "redis"]

    assert sqla_spans, "Expected SQLAlchemy child span"
    assert redis_spans, "Expected Redis child spans"
    assert all(f"{s.context.trace_id:032x}" == parent_trace_id for s in sqla_spans)
    assert all(f"{s.context.trace_id:032x}" == parent_trace_id for s in redis_spans)

    # Check redaction on Redis db.statement
    statements = [str((s.attributes or {}).get("db.statement", "")) for s in redis_spans]
    assert any(stmt == "SET investai:market:snapshot" for stmt in statements), statements
    assert any(stmt == "GET investai:market:snapshot" for stmt in statements), statements
    assert any(stmt == "EVALSHA investai:market:lock" for stmt in statements), statements

    blob = "\n".join(_all_span_values(redis_spans))
    assert SNAPSHOT_CANARY not in blob
    assert LOCK_TOKEN_CANARY not in blob
    assert REDIS_PASSWORD_CANARY not in blob


@pytest.mark.asyncio
async def test_redis_redaction_strips_auth_command_password(
    otel_exporter: InMemorySpanExporter,
) -> None:
    class _FakeSpan:
        def __init__(self) -> None:
            self.attributes: dict[str, Any] = {
                "db.statement": f"AUTH default {REDIS_PASSWORD_CANARY}",
                "db.query.text": f"AUTH default {REDIS_PASSWORD_CANARY}",
            }

        def is_recording(self) -> bool:
            return True

        def set_attribute(self, key: str, value: Any) -> None:
            self.attributes[key] = value

    span = _FakeSpan()
    redact_redis_request(span, None, ("AUTH", "default", REDIS_PASSWORD_CANARY), {})
    assert span.attributes["db.statement"] == "AUTH"
    assert REDIS_PASSWORD_CANARY not in span.attributes["db.statement"]
    assert span.attributes["db.query.text"] == "AUTH"


@pytest.mark.asyncio
async def test_pubsub_hub_emits_no_per_message_redis_spans(
    otel_exporter: InMemorySpanExporter,
) -> None:
    instrument_redis()
    server = FakeServer()
    pub_client = FakeRedis(server=server)
    store = RedisMarketStateStore(pub_client)

    def _factory() -> FakeRedis:
        return FakeRedis(server=server)

    hub = MarketWebSocketHub(
        store,
        redis_client=pub_client,
        pubsub_client_factory=_factory,
        channel="investai:test:otel:events",
    )
    await hub.start()
    try:
        await hub.wait_subscribed(timeout=3.0)
        # Let the initial post-SUBSCRIBE resync GET complete before clearing spans.
        await asyncio.sleep(0.05)
        otel_exporter.clear()
        # Publish 10 notifications; subscriber loop must not emit per-message Redis spans
        for _ in range(10):
            await pub_client.publish("investai:test:otel:events", "not-a-snapshot")
        await asyncio.sleep(0.15)
    finally:
        await hub.stop()
        await pub_client.aclose()

    sub_spans = [
        s
        for s in otel_exporter.get_finished_spans()
        if (s.attributes or {}).get("db.system") == "redis"
        and "PUBLISH" not in str((s.attributes or {}).get("db.statement", "")).upper()
    ]
    assert sub_spans == [], f"Unexpected Pub/Sub per-message spans: {[s.name for s in sub_spans]}"


def test_sampler_ratio_zero_keeps_trace_id_and_settings_validation() -> None:
    _reset_telemetry_for_tests()
    exporter = InMemorySpanExporter()
    provider = configure_telemetry("investai-test", exporter_mode="none", sampler_ratio=0.0)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        tracer = trace.get_tracer("test.sampler")
        flt = TraceContextFilter()
        with tracer.start_as_current_span("unsampled-span") as span:
            tid = f"{span.get_span_context().trace_id:032x}"
            assert HEX32_PATTERN.match(tid)
            record = logging.LogRecord(
                name="investai.sampler",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="hello",
                args=(),
                exc_info=None,
            )
            flt.filter(record)
            assert record.trace_id == tid  # type: ignore[attr-defined]
        assert exporter.get_finished_spans() == ()
    finally:
        _reset_telemetry_for_tests()

    with pytest.raises(ValidationError):
        Settings(OTEL_TRACES_SAMPLER_RATIO=-0.1)
    with pytest.raises(ValidationError):
        Settings(OTEL_TRACES_SAMPLER_RATIO=1.1)


@pytest.mark.asyncio
async def test_otlp_dead_collector_non_blocking_cooldown_and_bounded_shutdown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _reset_telemetry_for_tests()
    provider = configure_telemetry(
        "investai-test",
        exporter_mode="otlp",
        otlp_endpoint="http://127.0.0.1:1",
        sampler_ratio=1.0,
    )
    assert isinstance(provider, TracerProvider)

    # Cooldown filter allows 1 record per error type within 300 s
    cd_filter = _ExporterCooldownFilter(cooldown_seconds=300.0)
    r1 = logging.LogRecord(
        "opentelemetry.sdk.trace.export", logging.ERROR, "", 1, "conn refused", (), None
    )
    r2 = logging.LogRecord(
        "opentelemetry.sdk.trace.export", logging.ERROR, "", 1, "conn refused", (), None
    )
    assert cd_filter.filter(r1) is True
    assert cd_filter.filter(r2) is False

    tracer = trace.get_tracer("test.dead_otlp")
    t0 = time.monotonic()
    for i in range(5):
        with tracer.start_as_current_span(f"req-{i}"):
            pass
    enqueue_elapsed = time.monotonic() - t0
    assert enqueue_elapsed < 1.0

    with caplog.at_level(logging.ERROR):
        t1 = time.monotonic()
        await shutdown_telemetry(timeout_seconds=5.0)
        shutdown_elapsed = time.monotonic() - t1

    assert shutdown_elapsed <= 5.5
    exporter_errors = [
        rec
        for rec in caplog.records
        if rec.name.startswith("opentelemetry.exporter.otlp")
        or rec.name.startswith("opentelemetry.sdk.trace.export")
    ]
    assert len(exporter_errors) <= 1
    _reset_telemetry_for_tests()


@contextlib.contextmanager
def _root_logger_with(*handlers: logging.Handler) -> Generator[logging.Logger, None, None]:
    """Replace the root handlers inside the test body, after pytest has added its own."""
    root = logging.getLogger()
    level = root.level
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(root, "handlers", list(handlers))
        patch.setattr(root, "filters", [])
        try:
            yield root
        finally:
            root.setLevel(level)


def test_configure_logging_redacts_through_a_preexisting_stream_handler() -> None:
    # The Taskiq CLI calls logging.basicConfig before the worker startup hook runs.
    stream = io.StringIO()
    with _root_logger_with(logging.StreamHandler(stream)) as root:
        configure_logging("investai-worker")
        logging.getLogger("investai.tasks.probe").warning("token=%s", FAKE_SECRET_JWT)

        assert len(root.handlers) == 1
    line = json.loads(stream.getvalue())
    assert line["service"] == "investai-worker"
    assert line["message"] == "token=[REDACTED]"


@pytest.mark.asyncio
async def test_programmatic_migration_keeps_structured_logging(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'm.db').as_posix()}")
    with _root_logger_with() as root:
        configure_logging("investai-backend")
        try:
            await database.migrate_to_head(engine)
        finally:
            await engine.dispose()

        assert root.level == logging.INFO
        assert [type(h.formatter) for h in root.handlers] == [StructuredJsonFormatter]


def test_redis_redaction_drops_arguments_of_multiword_commands() -> None:
    span = MagicMock()
    span.attributes = {}

    redact_redis_request(span, None, ("SCRIPT LOAD", "return 'LUA_CANARY'"), {})

    span.set_attribute.assert_called_once_with("db.statement", "SCRIPT LOAD")


@pytest.mark.asyncio
async def test_ws_background_tasks_do_not_inherit_the_auth_span(
    otel_exporter: InMemorySpanExporter,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = UserModel(
        email="ws-otel-context@example.com",
        hashed_password="hashed-password",
        full_name="WS OTel Context",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    inherited: list[bool] = []
    original = MarketSocketSession._heartbeat_loop

    async def _probe(session: MarketSocketSession) -> None:
        inherited.append(trace.get_current_span().get_span_context().is_valid)
        await original(session)

    monkeypatch.setattr(MarketSocketSession, "_heartbeat_loop", _probe)
    main_module.app.state.market_ws_hub = MarketWebSocketHub(InMemoryMarketStateStore())
    ws = AsgiWebSocket(main_module.app, path=WS_MARKET_PATH)
    try:
        await ws.connect()
        await ws.authenticate(create_access_token(subject=str(user.id), role=user.role))
        assert (await ws.receive_json())["type"] == "auth.ok"
        await ws.send_json({"type": "pong"})
        await ws.disconnect()
    finally:
        main_module.app.state.market_ws_hub = None

    assert inherited == [False]
