import asyncio
import hmac
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import multiprocess
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.deps import get_db_session
from app.api.middleware.trace import RequestTraceMiddleware, get_current_request_id
from app.api.v1.endpoints import ws_market
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import AsyncSessionLocal, async_engine, init_db
from app.core.logging import configure_logging
from app.core.metrics import MetricsMiddleware, default_metrics
from app.core.telemetry import (
    configure_telemetry,
    instrument_fastapi_app,
    instrument_redis,
    instrument_sqlalchemy_engine,
    shutdown_telemetry,
)
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator
from app.infrastructure.cache.redis_market_state import open_market_state
from app.infrastructure.realtime.ws_market_hub import (
    MarketWebSocketHub,
    WsLimits,
    build_pubsub_client,
)
from app.schemas.envelope import APIErrorResponse, ErrorDetail, ResponseMeta, SubErrorDetail
from app.services.market_bar_sync import MarketBarSync
from app.services.market_price_sync import MarketPriceSync

logger = logging.getLogger("investai.api")


def _market_prewarm_enabled() -> bool:
    """Background market pre-warming stays off under tests so they remain offline."""
    if os.environ.get("TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
        return False
    return settings.ENVIRONMENT.lower() not in {"test", "testing"}


def _market_freshness_policy() -> FreshnessPolicy:
    """Real-price freshness thresholds from settings; invalid values fail startup (L-03)."""
    return FreshnessPolicy(
        delayed_after_seconds=settings.MARKET_DATA_DELAYED_AFTER_SECONDS,
        stale_after_seconds=settings.MARKET_DATA_STALE_AFTER_SECONDS,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan context manager for startup and shutdown hooks."""
    configure_logging("investai-backend")
    configure_telemetry("investai-backend")
    instrument_sqlalchemy_engine(async_engine)
    instrument_redis()
    PublicMarket10YProvider.FRESHNESS_POLICY = _market_freshness_policy()
    # Startup: bring the schema to the latest migration (PostgreSQL or local SQLite)
    await init_db()
    # Shared market state (L-05, D3): "redis" must answer PING or startup fails
    market_store, redis_client = await open_market_state(
        settings.MARKET_STATE_BACKEND, settings.REDIS_URL
    )
    coordinator = MarketSyncCoordinator(market_store)
    PublicMarket10YProvider.configure_shared_state(market_store, coordinator)
    # Market socket fan-out (L-06, T-1.2.7): one Pub/Sub subscription per worker
    ws_hub = MarketWebSocketHub(
        market_store,
        limits=WsLimits.from_settings(settings),
        redis_client=redis_client,
        pubsub_client_factory=(
            partial(build_pubsub_client, settings.REDIS_URL) if redis_client is not None else None
        ),
    )
    await ws_hub.start()
    app.state.market_ws_hub = ws_hub
    prewarm_enabled = _market_prewarm_enabled()
    if prewarm_enabled:
        # Warm live quotes and main series without delaying startup. Every worker runs the
        # loop; only the lease holder calls providers and persists (real prices and closed bars)
        price_sync = MarketPriceSync(AsyncSessionLocal)
        bar_sync = MarketBarSync(AsyncSessionLocal)
        PublicMarket10YProvider.start_background_sync(
            on_real_prices=price_sync.persist,
            on_real_bars=bar_sync.persist_bars,
            on_connector_attempt=default_metrics.record_connector_call,
        )
    try:
        yield
    finally:
        # Before the lease release and the Redis client close: closes every socket with 1001
        await ws_hub.stop()
        app.state.market_ws_hub = None
        if prewarm_enabled:
            await PublicMarket10YProvider.stop_background_sync()
        # Compare-and-delete: frees the lease at once instead of waiting for it to expire
        await coordinator.release()
        PublicMarket10YProvider.configure_shared_state(None, None)
        if redis_client is not None:
            await redis_client.aclose()
        # Shutdown: clean disposal of connection pool
        await async_engine.dispose()
        await shutdown_telemetry()
        multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
        if multiproc_dir and os.path.isdir(multiproc_dir):
            multiprocess.mark_process_dead(os.getpid(), multiproc_dir)


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description=(
        "InvestAI API — Plataforma de Gestión de Portafolios y Evaluación Determinista "
        "de Riesgo Financiero para Renta Fija y Renta Variable."
    ),
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# Trace and latency measurement middleware (OBS-01)
app.add_middleware(RequestTraceMiddleware)

# Prometheus RED metrics middleware (Módulo 8.3)
app.add_middleware(MetricsMiddleware)

# Strict CORS configuration for authorized frontend origins (SEC-01)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "X-Execution-Time-Ms", "X-Trace-ID"],
)

# Structured JSON logs and OpenTelemetry tracing (L-06, T-1.2.8)
configure_logging("investai-backend")
configure_telemetry("investai-backend")
instrument_fastapi_app(app)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Custom structured response conforming to APIErrorResponse for HTTP exceptions (ARQ-02, SEC-02, SEC-03)."""
    request_id = (
        get_current_request_id() or request.headers.get("X-Request-ID") or str(uuid.uuid4())
    )
    if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        logger.error(
            f"HTTP {exc.status_code} internal error [req_id={request_id}] on {request.method} {request.url.path}: {exc.detail}"
        )
        error_code = "INTERNAL_SERVER_ERROR"
        safe_message = "An internal server error occurred."
    else:
        status_code_map = {
            status.HTTP_400_BAD_REQUEST: "BAD_REQUEST",
            status.HTTP_401_UNAUTHORIZED: "UNAUTHORIZED",
            status.HTTP_403_FORBIDDEN: "FORBIDDEN",
            status.HTTP_404_NOT_FOUND: "NOT_FOUND",
            status.HTTP_409_CONFLICT: "CONFLICT",
            status.HTTP_413_CONTENT_TOO_LARGE: "PAYLOAD_TOO_LARGE",
            status.HTTP_422_UNPROCESSABLE_CONTENT: "VALIDATION_ERROR",
            status.HTTP_429_TOO_MANY_REQUESTS: "RATE_LIMIT_EXCEEDED",
        }
        error_code = status_code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        safe_message = str(exc.detail)

    error_payload = APIErrorResponse(
        success=False,
        error=ErrorDetail(
            code=error_code,
            message=safe_message,
            details=[],
        ),
        meta=ResponseMeta(request_id=request_id),
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=error_payload.model_dump(mode="json"),
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Custom structured response conforming to APIErrorResponse for Pydantic validation errors (ARQ-02)."""
    request_id = (
        get_current_request_id() or request.headers.get("X-Request-ID") or str(uuid.uuid4())
    )
    sub_errors = [
        SubErrorDetail(
            field=".".join(str(loc) for loc in err.get("loc", [])) if err.get("loc") else None,
            issue=str(err.get("msg", "Validation error")),
        )
        for err in exc.errors()
    ]
    error_payload = APIErrorResponse(
        success=False,
        error=ErrorDetail(
            code="VALIDATION_ERROR",
            message="Error de validación en los datos de entrada.",
            details=sub_errors,
        ),
        meta=ResponseMeta(request_id=request_id),
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=error_payload.model_dump(mode="json"),
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Unhandled internal server errors with internal logging, sanitized client output and APIErrorResponse envelope (SEC-02, ARQ-02)."""
    request_id = (
        get_current_request_id() or request.headers.get("X-Request-ID") or str(uuid.uuid4())
    )
    logger.exception(
        f"Unhandled server error [req_id={request_id}] on {request.method} {request.url.path}: {exc}"
    )
    error_payload = APIErrorResponse(
        success=False,
        error=ErrorDetail(
            code="INTERNAL_SERVER_ERROR",
            message="An internal server error occurred.",
            details=[],
        ),
        meta=ResponseMeta(request_id=request_id),
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=error_payload.model_dump(mode="json"),
    )


@app.get("/", tags=["Health"])
async def root() -> dict:
    """Root entrypoint providing sanitized service status and metadata (SEC-02)."""
    return {
        "app": settings.PROJECT_NAME,
        "version": "1.0.0",
        "status": "online",
        "docs": "/docs",
        "api_v1": settings.API_V1_STR,
    }


@app.get("/health/liveness", tags=["Health"])
async def liveness_probe() -> dict:
    """Liveness probe to confirm that the event loop is active and responsive without I/O (OBS-02)."""
    return {"status": "alive"}


@app.get("/health/readiness", tags=["Health"])
async def readiness_probe(
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> JSONResponse:
    """Readiness probe evaluating database dependency connectivity with strict timeout (OBS-02)."""
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=1.5)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ready",
                "database": {
                    "status": "up",
                    "latency_ms": latency_ms,
                },
                "timestamp": datetime.now(UTC).isoformat(),
                "environment": settings.ENVIRONMENT,
            },
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        logger.error(f"Readiness check failed after {latency_ms}ms: {exc}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "database": {
                    "status": "down",
                    "latency_ms": latency_ms,
                    "error": "Database connectivity check failed or timed out.",
                },
                "timestamp": datetime.now(UTC).isoformat(),
                "environment": settings.ENVIRONMENT,
            },
        )


@app.get("/health", tags=["Health"])
async def health_check(
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> JSONResponse:
    """Health check endpoint preserving backward compatibility with readiness validation."""
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=1.5)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "healthy",
                "database": "connected",
                "latency_ms": latency_ms,
                "timestamp": datetime.now(UTC).isoformat(),
                "environment": settings.ENVIRONMENT,
            },
        )
    except Exception as exc:
        logger.error(f"Health check failed: {exc}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "database": "disconnected",
                "timestamp": datetime.now(UTC).isoformat(),
                "environment": settings.ENVIRONMENT,
            },
        )


@app.get("/metrics", tags=["Observability"], include_in_schema=False)
async def prometheus_metrics(request: Request) -> Response:
    """
    Prometheus metrics endpoint exporting RED telemetry and scheduler counters.
    Protected by optional bearer scrape token if configured in settings (Módulo 8.3).
    """
    if settings.METRICS_SCRAPE_TOKEN:
        auth_header = request.headers.get("Authorization", "")
        token = ""
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        elif "X-Metrics-Token" in request.headers:
            token = request.headers["X-Metrics-Token"].strip()

        if not hmac.compare_digest(
            token.encode("utf-8"), settings.METRICS_SCRAPE_TOKEN.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing Prometheus scrape token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    for feed, freshness in (
        ("quotes", PublicMarket10YProvider.freshness_status()),
        ("fx", PublicMarket10YProvider.fx_freshness_status()),
    ):
        default_metrics.record_market_freshness(
            feed,
            freshness.data_freshness.value,
            freshness.age_seconds,
        )

    payload, content_type = default_metrics.generate_metrics_payload()
    return Response(content=payload, media_type=content_type)


# Register Version 1 Routers
app.include_router(api_router, prefix=settings.API_V1_STR)

# Authenticated market socket (L-06, T-1.2.7), outside the versioned REST prefix
app.include_router(ws_market.router)
