"""
Contract tests for the shared database harness in ``tests/conftest.py`` (L-00b, ADR-0007).

The ``postgres_only`` tests run only when ``TEST_DATABASE_URL`` points at PostgreSQL; the
completeness guard (D11) runs in both modes.
"""

import ast
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.integration

INTEGRATION_DIR = Path(__file__).resolve().parent
ENGINE_FACTORIES = frozenset({"create_async_engine", "create_engine"})
# Alembic tests that pin their own SQLite URL until L-09 (ADR-0007, D1), plus the migration 002
# hardening tests, which need a disposable PostgreSQL database and an injected sync connection.
# The L-05 multi-process market sync test (redis_real + postgres_only) and its worker module:
# two OS processes only see committed rows, which the rollback harness never produces.
ENGINE_GUARD_EXEMPT = frozenset(
    {
        "test_db_migrations_startup.py",
        "test_alembic_lifecycle.py",
        "test_migration_002_hardening.py",
        "test_migration_003_b2b.py",
        "test_migration_005_006_valuation.py",
        "test_migration_008_timescaledb.py",
        "test_multiworker_market_sync.py",
        "multiworker_market_sync_worker.py",
    }
)


def _engine_factory_calls(source: str) -> list[int]:
    """Return the line numbers where the module calls an engine factory, aliases included."""
    tree = ast.parse(source)
    factory_names = set(ENGINE_FACTORIES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            factory_names.update(
                alias.asname
                for alias in node.names
                if alias.name in ENGINE_FACTORIES and alias.asname
            )
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name in factory_names:
            lines.append(node.lineno)
    return lines


def test_engine_guard_detects_direct_attribute_and_aliased_calls() -> None:
    source = (
        "import sqlalchemy as sa\n"
        "from sqlalchemy.ext.asyncio import create_async_engine as cae\n"
        "a = sa.create_engine('sqlite://')\n"
        "b = cae('sqlite+aiosqlite://')\n"
        "text = 'create_engine is only mentioned here'\n"
    )

    assert _engine_factory_calls(source) == [3, 4]


@pytest.mark.postgres_only
async def test_engine_dialect_is_postgresql(test_engine: AsyncEngine) -> None:
    assert test_engine.dialect.name == "postgresql"


@pytest.mark.postgres_only
async def test_committed_request_is_invisible_to_a_second_connection(
    async_client: httpx.AsyncClient, db_session: AsyncSession, test_engine: AsyncEngine
) -> None:
    # Arrange
    email = "harness.isolation@investai.com"
    payload = {"email": email, "full_name": "Harness Isolation", "password": "HarnessPass!123"}

    # Act: the register endpoint commits its session
    response = await async_client.post("/api/v1/auth/register", json=payload)

    # Assert: the row exists on the test's connection, but the commit only released a
    # savepoint inside the outer transaction, so a second connection cannot see it
    assert response.status_code == 201
    count_sql = text("SELECT count(*) FROM users WHERE email = :email")
    assert (await db_session.execute(count_sql, {"email": email})).scalar_one() == 1
    async with test_engine.connect() as other_connection:
        result = await other_connection.execute(count_sql, {"email": email})
        assert result.scalar_one() == 0


@pytest.mark.postgres_only
async def test_numeric_20_8_keeps_exact_decimal(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text("SELECT CAST(:v AS NUMERIC(20, 8))"), {"v": Decimal("0.00000001")}
    )

    value = result.scalar_one()

    assert isinstance(value, Decimal)
    assert value == Decimal("0.00000001")


def test_integration_tests_do_not_create_their_own_engine() -> None:
    offenders = {
        path.name: lines
        for path in sorted(INTEGRATION_DIR.glob("*.py"))
        if path.name not in ENGINE_GUARD_EXEMPT
        and (lines := _engine_factory_calls(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}, (
        "Integration tests must use the shared harness fixtures in tests/conftest.py "
        f"(ADR-0007, D11); engine factory calls found: {offenders}"
    )
