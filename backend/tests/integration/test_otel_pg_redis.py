"""
Integration tests for OpenTelemetry instrumentation against real PostgreSQL 16
and disposable Redis (L-06, T-1.2.8).

Reuses ``test_engine`` from ``conftest.py`` (never calls ``create_async_engine``).
"""

from __future__ import annotations

import os

import pytest
from app.core.telemetry import (
    _reset_telemetry_for_tests,
    configure_telemetry,
    instrument_redis,
    instrument_sqlalchemy_engine,
)
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = [pytest.mark.integration, pytest.mark.postgres_only, pytest.mark.redis_real]

CANARY_PAYLOAD = "REAL_REDIS_CANARY_PAYLOAD_777"
CANARY_LOCK = "REAL_REDIS_LOCK_TOKEN_888"


@pytest.mark.asyncio
async def test_otel_real_postgres_and_redis_child_spans_redacted(
    test_engine: AsyncEngine,
) -> None:
    redis_url = os.environ["TEST_REDIS_URL"]
    _reset_telemetry_for_tests()
    exporter = InMemorySpanExporter()
    provider = configure_telemetry("investai-integration", exporter_mode="none", sampler_ratio=1.0)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrument_sqlalchemy_engine(test_engine)
    instrument_redis()

    client = Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=3)
    try:
        tracer = trace.get_tracer("test.integration")
        with tracer.start_as_current_span("pg-and-redis-root") as root:
            root_trace_id = f"{root.get_span_context().trace_id:032x}"
            async with test_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

            await client.set("investai:otel:test", CANARY_PAYLOAD)
            await client.get("investai:otel:test")
            sha = await client.script_load(
                "if redis.call('GET', KEYS[1]) == ARGV[1] then return 1 else return 0 end"
            )
            await client.evalsha(sha, 1, "investai:otel:lock", CANARY_LOCK)
            await client.delete("investai:otel:test", "investai:otel:lock")
    finally:
        await client.aclose()
        _reset_telemetry_for_tests()

    spans = list(exporter.get_finished_spans())
    pg_spans = [s for s in spans if (s.attributes or {}).get("db.system") == "postgresql"]
    redis_spans = [s for s in spans if (s.attributes or {}).get("db.system") == "redis"]

    assert pg_spans, "Expected PostgreSQL child span"
    assert redis_spans, "Expected Redis child spans"
    assert all(f"{s.context.trace_id:032x}" == root_trace_id for s in pg_spans)
    assert all(f"{s.context.trace_id:032x}" == root_trace_id for s in redis_spans)

    statements = [str((s.attributes or {}).get("db.statement", "")) for s in redis_spans]
    assert any(stmt == "SET investai:otel:test" for stmt in statements), statements
    assert any(stmt == "GET investai:otel:test" for stmt in statements), statements
    assert any(stmt == "EVALSHA investai:otel:lock" for stmt in statements), statements

    for span in redis_spans:
        for val in (span.attributes or {}).values():
            assert CANARY_PAYLOAD not in str(val)
            assert CANARY_LOCK not in str(val)
