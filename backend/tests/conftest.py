"""
Shared database harness for the InvestAI backend test suite (L-00b, ADR-0007).

Two modes, chosen by ``TEST_DATABASE_URL``:

- PostgreSQL (CI, optional locally): the schema comes from ``alembic upgrade head`` once per
  pytest session; every test runs on its own ``NullPool`` connection inside an outer
  transaction that is rolled back at teardown. Application commits only release savepoints.
- SQLite (local default until L-09): a new in-memory engine per test, built with
  ``create_all`` and no savepoints. Tests marked ``postgres_only`` are skipped.

``DATABASE_URL`` is pinned before the first ``import app`` so the runtime SQLite fallback never
probes PostgreSQL and Alembic, the app and the harness share one database (D6).

On PostgreSQL every session of a test shares one asyncpg connection, so sessions must not run
queries concurrently (no ``asyncio.gather`` over database work, no background sync overlapping
``db_session``). A future concurrency test needs its own committed engine and ``postgres_only``.
"""

from __future__ import annotations

import os

from tests.db_guard import assert_test_database_url

TEST_DATABASE_URL: str | None = os.environ.get("TEST_DATABASE_URL") or None
SQLITE_MEMORY_URL = "sqlite+aiosqlite:///:memory:"
# Validated before DATABASE_URL is pinned, so no app code ever sees a non-test database (D9).
if TEST_DATABASE_URL is not None:
    assert_test_database_url(TEST_DATABASE_URL)
# Deliberately overrides any developer DATABASE_URL for the test process: tests never touch
# the development database.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL or SQLITE_MEMORY_URL

from collections.abc import AsyncGenerator, Generator  # noqa: E402

import app.models  # noqa: E402, F401  # registers every ORM table on Base.metadata
import httpx  # noqa: E402
from alembic import command  # noqa: E402
from app import main as main_module  # noqa: E402
from app.api import deps as deps_module  # noqa: E402
from app.core import database as database_module  # noqa: E402
from app.core.database import Base, build_alembic_config  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool  # noqa: E402

try:
    import pytest
    import pytest_asyncio  # noqa: F401  # availability probe
except ImportError:
    # Graceful fallback when running under pure unittest runner without pytest installed
    class _MockPytest:
        @staticmethod
        def fixture(*args, **kwargs):
            if len(args) == 1 and callable(args[0]) and not kwargs:
                return args[0]

            def decorator(func):
                return func

            return decorator

    pytest = _MockPytest()

USES_POSTGRES = TEST_DATABASE_URL is not None
SQLITE_MODE_WARNING = (
    "InvestAI DB harness: SQLite mode (TEST_DATABASE_URL is not set). "
    "postgres_only tests are skipped and PostgreSQL is NOT tested (ADR-0007, D2)."
)


def pytest_report_header(config) -> str:
    if USES_POSTGRES:
        url = make_url(TEST_DATABASE_URL)
        return f"InvestAI DB harness: PostgreSQL ({url.host}:{url.port}/{url.database})"
    return SQLITE_MODE_WARNING


def pytest_collection_modifyitems(config, items) -> None:
    skip_postgres = pytest.mark.skip(reason="postgres_only: TEST_DATABASE_URL is not set")
    skip_redis = pytest.mark.skip(reason="redis_real: TEST_REDIS_URL is not set")
    uses_redis = bool(os.environ.get("TEST_REDIS_URL"))
    for item in items:
        if not USES_POSTGRES and "postgres_only" in item.keywords:
            item.add_marker(skip_postgres)
        if not uses_redis and "redis_real" in item.keywords:
            item.add_marker(skip_redis)


@pytest.fixture(scope="session")
def migrated_test_database() -> Generator[str | None, None, None]:
    """
    PostgreSQL mode: brings the test database to ``alembic upgrade head`` once per session (D3).
    Synchronous on purpose: without a running loop, ``alembic/env.py`` uses ``asyncio.run``.
    """
    if not USES_POSTGRES:
        yield None
        return
    cfg = build_alembic_config()
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL.replace("%", "%%"))
    command.upgrade(cfg, "head")
    yield TEST_DATABASE_URL


@pytest.fixture
async def test_engine(migrated_test_database: str | None) -> AsyncGenerator[AsyncEngine, None]:
    """Per-test engine created on the test's own event loop (D5)."""
    if USES_POSTGRES:
        engine = create_async_engine(migrated_test_database, poolclass=NullPool)
    else:
        engine = create_async_engine(
            SQLITE_MEMORY_URL,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(engine.sync_engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def session_factory(
    test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """
    Session factory every database access in the test goes through (architecture points 3-5).

    PostgreSQL: sessions join an outer transaction on one connection through savepoints, and
    the outer transaction is rolled back at teardown. SQLite: sessions bind to the per-test
    in-memory engine. In both modes the app's own session factory and engine are replaced so
    code paths that bypass ``get_db_session`` (lifespan, background sync) hit the same database.
    """
    async with test_engine.connect() as connection:
        outer_transaction = await connection.begin() if USES_POSTGRES else None
        factory = async_sessionmaker(
            bind=connection if USES_POSTGRES else test_engine,
            class_=AsyncSession,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        for module in (database_module, deps_module, main_module):
            monkeypatch.setattr(module, "AsyncSessionLocal", factory)
        for module in (database_module, main_module):
            monkeypatch.setattr(module, "async_engine", test_engine)
        monkeypatch.setattr(database_module, "_db_initialized", True)
        try:
            yield factory
        finally:
            if outer_transaction is not None and outer_transaction.is_active:
                await outer_transaction.rollback()


@pytest.fixture
async def db_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    """Session for seeding and asserting; uncommitted work is discarded at teardown."""
    async with session_factory() as session:
        yield session


@pytest.fixture
async def async_client(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """ASGI client whose ``get_db_session`` yields sessions from the harness factory."""

    async def _override_get_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    main_module.app.dependency_overrides[deps_module.get_db_session] = _override_get_db_session
    transport = httpx.ASGITransport(app=main_module.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        main_module.app.dependency_overrides.pop(deps_module.get_db_session, None)
