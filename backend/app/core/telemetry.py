"""
OpenTelemetry tracing bootstrap, instrumentation helpers, Redis statement redaction,
and bounded shutdown (L-06, T-1.2.8).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import weakref
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings

logger = logging.getLogger("investai.telemetry")

EXPORTER_COOLDOWN_SECONDS = 300.0
SHUTDOWN_TIMEOUT_SECONDS = 5.0
OTLP_EXPORT_TIMEOUT_SECONDS = 3
OTLP_MAX_QUEUE_SIZE = 2048
FASTAPI_EXCLUDED_URLS = "/metrics,/health,/ws/market"

_EXPORTER_LOGGER_NAMES = (
    "opentelemetry.exporter.otlp",
    "opentelemetry.exporter.otlp.proto.http",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.sdk.trace.export",
)

# Commands whose arguments must never appear in db.statement (credentials/admin/script metadata).
_REDIS_NO_KEY_COMMANDS = frozenset(
    {
        "ACL",
        "AUTH",
        "CLIENT",
        "COMMAND",
        "CONFIG",
        "DBSIZE",
        "FLUSHALL",
        "FLUSHDB",
        "HELLO",
        "INFO",
        "MODULE",
        "PING",
        "QUIT",
        "SCRIPT",
        "SELECT",
        "TIME",
    }
)


class _ExporterCooldownFilter(logging.Filter):
    """Rate-limit exporter errors to one line per error type per cooldown window."""

    def __init__(self, cooldown_seconds: float = EXPORTER_COOLDOWN_SECONDS) -> None:
        super().__init__()
        self._cooldown_seconds = cooldown_seconds
        self._last_emitted: dict[str, float] = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        err_key = (
            record.exc_info[0].__name__
            if record.exc_info and record.exc_info[0] is not None
            else str(record.msg)[:80]
        )
        key = f"{record.name}:{record.levelname}:{err_key}"
        now = time.monotonic()
        with self._lock:
            last = self._last_emitted.get(key)
            if last is not None and (now - last) < self._cooldown_seconds:
                return False
            self._last_emitted[key] = now
            return True


def _decode_arg(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def redact_redis_request(
    span: Any,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    """
    Rewrite Redis ``db.statement`` to keep only the command name and first key.

    Prevents snapshot payloads, leader tokens, Lua source, and ``AUTH`` credentials
    from ever reaching exported spans.
    """
    if span is None or not span.is_recording():
        return

    if not args:
        safe_stmt = "PIPELINE"
    else:
        # redis-py sends some commands as one string ("SCRIPT LOAD"), followed by their args.
        cmd = _decode_arg(args[0]).upper()
        if cmd.split(" ", 1)[0] in _REDIS_NO_KEY_COMMANDS:
            safe_stmt = cmd
        elif cmd in {"EVAL", "EVALSHA"}:
            safe_stmt = cmd
            if len(args) >= 4:
                try:
                    numkeys = int(args[2])
                except (TypeError, ValueError):
                    numkeys = 0
                if numkeys >= 1:
                    safe_stmt = f"{cmd} {_decode_arg(args[3])}"
        elif len(args) >= 2:
            safe_stmt = f"{cmd} {_decode_arg(args[1])}"
        else:
            safe_stmt = cmd

    span.set_attribute("db.statement", safe_stmt)
    existing_attrs = getattr(span, "attributes", None)
    if isinstance(existing_attrs, dict) and "db.query.text" in existing_attrs:
        span.set_attribute("db.query.text", safe_stmt)


_provider: TracerProvider | None = None
_cooldown_filter = _ExporterCooldownFilter(EXPORTER_COOLDOWN_SECONDS)
_instrumented_engines: weakref.WeakSet[Any] = weakref.WeakSet()
_instrumented_apps: weakref.WeakSet[Any] = weakref.WeakSet()
_redis_instrumented = False
_sqlalchemy_instrumentor = SQLAlchemyInstrumentor()
_redis_instrumentor = RedisInstrumentor()


def _install_exporter_cooldown() -> None:
    for name in _EXPORTER_LOGGER_NAMES:
        exp_logger = logging.getLogger(name)
        if not any(isinstance(flt, _ExporterCooldownFilter) for flt in exp_logger.filters):
            exp_logger.addFilter(_cooldown_filter)


def configure_telemetry(
    service_name: str,
    *,
    exporter_mode: str | None = None,
    otlp_endpoint: str | None = None,
    sampler_ratio: float | None = None,
) -> TracerProvider:
    """
    Idempotently initialize the global OpenTelemetry TracerProvider.

    ``exporter_mode="none"`` keeps a valid active trace/span context for log correlation
    without attaching any network exporter.
    """
    global _provider
    if _provider is not None:
        return _provider

    mode = settings.OTEL_EXPORTER if exporter_mode is None else exporter_mode
    endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT if otlp_endpoint is None else otlp_endpoint
    ratio = settings.OTEL_TRACES_SAMPLER_RATIO if sampler_ratio is None else sampler_ratio

    _install_exporter_cooldown()

    resource = Resource.create(
        {
            "service.name": service_name,
            "deployment.environment": settings.ENVIRONMENT,
        }
    )
    sampler = ParentBased(TraceIdRatioBased(ratio))
    provider = TracerProvider(resource=resource, sampler=sampler)

    if mode == "console":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    elif mode == "otlp":
        exporter = OTLPSpanExporter(
            endpoint=f"{endpoint.rstrip('/')}/v1/traces",
            timeout=OTLP_EXPORT_TIMEOUT_SECONDS,
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                max_queue_size=OTLP_MAX_QUEUE_SIZE,
            )
        )

    trace.set_tracer_provider(provider)
    _provider = provider
    return provider


def instrument_fastapi_app(app: FastAPI) -> None:
    """Instrument FastAPI while excluding health, metrics, and WebSocket routes."""
    if app in _instrumented_apps:
        return
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=FASTAPI_EXCLUDED_URLS,
    )
    app.middleware_stack = None
    _instrumented_apps.add(app)


def instrument_sqlalchemy_engine(engine: AsyncEngine) -> None:
    """Instrument an async SQLAlchemy engine's underlying sync_engine idempotently."""
    sync_engine = getattr(engine, "sync_engine", None)
    if not isinstance(sync_engine, Engine) or sync_engine in _instrumented_engines:
        return
    if _sqlalchemy_instrumentor.is_instrumented_by_opentelemetry:
        return
    _sqlalchemy_instrumentor.instrument(
        engine=sync_engine,
        enable_commenter=False,
    )
    _instrumented_engines.add(sync_engine)


def instrument_redis() -> None:
    """Instrument Redis commands globally with statement redaction."""
    global _redis_instrumented
    if _redis_instrumented:
        return
    _redis_instrumentor.instrument(request_hook=redact_redis_request)
    _redis_instrumented = True


def uninstrument_redis_client(client: Any) -> None:
    """Disable instrumentation on a dedicated Redis client (e.g. Pub/Sub subscriber)."""
    RedisInstrumentor.uninstrument_client(client)


async def shutdown_telemetry(timeout_seconds: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
    """Flush and shut down the active TracerProvider without stalling shutdown."""
    provider = _provider
    if provider is None:
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(provider.shutdown), timeout=timeout_seconds)
    except TimeoutError:
        logger.warning("otel_shutdown_timed_out timeout_seconds=%s", timeout_seconds)
    except Exception as exc:
        logger.warning("otel_shutdown_failed error=%s", type(exc).__name__)


def _reset_telemetry_for_tests() -> None:
    """Reset global tracer provider and instrumentors between isolated unit tests."""
    global _provider, _redis_instrumented

    for app in list(_instrumented_apps):
        with contextlib.suppress(Exception):
            FastAPIInstrumentor.uninstrument_app(app)
    _instrumented_apps.clear()

    if _sqlalchemy_instrumentor.is_instrumented_by_opentelemetry or _instrumented_engines:
        with contextlib.suppress(Exception):
            _sqlalchemy_instrumentor.uninstrument()
    _instrumented_engines.clear()

    if _redis_instrumentor.is_instrumented_by_opentelemetry or _redis_instrumented:
        with contextlib.suppress(Exception):
            _redis_instrumentor.uninstrument()
    _redis_instrumented = False

    _provider = None
    trace._TRACER_PROVIDER_SET_ONCE._done = False  # noqa: SLF001
    trace._TRACER_PROVIDER = None  # noqa: SLF001
