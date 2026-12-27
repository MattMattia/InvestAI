"""
Integration tests for L-08c Spec 01 (OBS-G1-08, OBS-G1-09):
- Commit before response on all routes (§2.1 bis)
- Migration 007 roundtrip (§2.1)
- Idempotency-Key on POST /portfolios, POST /orders, POST /portfolios/{id}/rebalance (§2.2)
- Optimistic version control on holdings and portfolio uploads (§2.3)
- Monotonic market price persistence (§2.4)
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config
from app import main as main_module
from app.api import deps as deps_module
from app.core.security import create_access_token, get_password_hash
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_BACKEND_DIR = Path(__file__).resolve().parents[2]
REV_006 = "006_normalize_asset_taxonomy"
REV_007 = "007_idempotency_version_obs_at"

pytestmark = pytest.mark.integration


async def _create_trader(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    prefix: str = "l08c",
) -> tuple[UserModel, dict[str, str]]:
    user_uuid = uuid.uuid4()
    email = f"{prefix}_{user_uuid.hex[:10]}@investai.test"
    user = UserModel(
        id=user_uuid,
        email=email,
        hashed_password=get_password_hash("StrongPass!123", rounds=4),
        full_name="L08c Trader",
        is_active=True,
        role=UserRole.TRADER,
        investor_profile="MODERATE",
    )
    async with session_factory() as session:
        session.add(user)
        await session.commit()
    token = create_access_token(user_uuid, UserRole.TRADER, email=email)
    return user, {"Authorization": f"Bearer {token}"}


def _walk_dependants(dep: Dependant) -> list[Dependant]:
    found: list[Dependant] = [dep]
    for sub in dep.dependencies:
        found.extend(_walk_dependants(sub))
    return found


# ---------------------------------------------------------------------------
# Criterion 12: Commit before response (§2.1 bis)
# ---------------------------------------------------------------------------


def _iter_api_routes(routes: list[Any], prefix: str = "") -> list[tuple[str, APIRoute]]:
    found: list[tuple[str, APIRoute]] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append((f"{prefix}{route.path}", route))
        elif hasattr(route, "original_router"):
            sub_prefix = f"{prefix}{getattr(route.include_context, 'prefix', '')}"
            found.extend(_iter_api_routes(route.original_router.routes, sub_prefix))
        elif hasattr(route, "routes"):
            sub_prefix = f"{prefix}{getattr(route, 'path', '')}"
            found.extend(_iter_api_routes(route.routes, sub_prefix))
    return found


def test_criterion_12_all_routes_use_function_scope_for_db_session() -> None:
    """Every route and sub-dependency using get_db_session must declare scope='function'."""
    bad_routes: list[str] = []
    db_dep_count = 0

    for full_path, route in _iter_api_routes(main_module.app.routes):
        for dep in _walk_dependants(route.dependant):
            if dep.call is deps_module.get_db_session:
                db_dep_count += 1
                if dep.scope != "function":
                    bad_routes.append(
                        f"{','.join(sorted(route.methods))} {full_path} (scope={dep.scope!r})"
                    )

    assert db_dep_count >= 35
    assert bad_routes == [], f"Routes with non-function DB session scope: {bad_routes}"


async def test_criterion_12_commit_failure_returns_500_never_201(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """If session.commit() raises, POST /portfolios and POST /{id}/cash-movements return 500."""
    user, headers = await _create_trader(session_factory, prefix="commitfail")

    # Seed one portfolio before wiring the failing commit override
    portfolio_id = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            PortfolioModel(
                id=portfolio_id,
                user_id=str(user.id),
                name="Commit Fail Target",
                cash_balance_ars=Decimal("1000.00"),
                cash_balance_usd=Decimal("0.00"),
            )
        )
        await session.commit()

    class _FailingCommitSession(AsyncSession):
        async def commit(self) -> None:
            raise RuntimeError("simulated commit failure")

    failing_factory = async_sessionmaker(
        bind=session_factory.kw["bind"],
        class_=_FailingCommitSession,
        autoflush=False,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    async def _override_failing_db() -> AsyncGenerator[AsyncSession, None]:
        async with failing_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    main_module.app.dependency_overrides[deps_module.get_db_session] = _override_failing_db
    transport = httpx.ASGITransport(app=main_module.app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res_portfolio = await client.post(
                "/api/v1/portfolios",
                headers=headers,
                json={"name": "Should Fail Commit"},
            )
            assert res_portfolio.status_code == 500

            res_cash = await client.post(
                f"/api/v1/portfolios/{portfolio_id}/cash-movements",
                headers={**headers, "Idempotency-Key": "commit-fail-cash-01"},
                json={"currency": "ARS", "direction": "DEPOSIT", "amount": "500.00"},
            )
            assert res_cash.status_code == 500
    finally:
        main_module.app.dependency_overrides.pop(deps_module.get_db_session, None)


# ---------------------------------------------------------------------------
# Migration 007 (§2.1): 006 -> 007 -> 006 -> 007 with existing rows
# ---------------------------------------------------------------------------


def _seed_006_rows_sqlite(conn: sqlite3.Connection) -> dict[str, str]:
    now = datetime.now(UTC).isoformat()
    user_id = str(uuid.uuid4())
    portfolio_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO users (id, email, hashed_password, full_name, is_active, role, "
        "investor_profile, created_at, updated_at) "
        "VALUES (?, ?, 'hash', 'Mig007 User', 1, 'TRADER', 'MODERATE', ?, ?)",
        (user_id, f"m007_{user_id[:8]}@investai.test", now, now),
    )
    conn.execute(
        "INSERT INTO assets (ticker, name, asset_type, currency, sector, market, price_unit) "
        "VALUES ('GGAL', 'Galicia', 'EQUITY', 'ARS', 'FINANCIAL_SERVICES', 'BYMA', 1)"
    )
    conn.execute(
        "INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, "
        "cash_balance_usd, updated_at) "
        "VALUES (?, ?, 'Mig007 Portfolio', 'MODERATE', 10000, 0, ?)",
        (portfolio_id, user_id, now),
    )
    conn.execute(
        "INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, "
        "current_price, price_scale_unverified) "
        "VALUES (?, 'GGAL', 10, 5000, 5100, 0)",
        (portfolio_id,),
    )
    conn.commit()
    return {"user_id": user_id, "portfolio_id": portfolio_id}


def _assert_007_sqlite(conn: sqlite3.Connection, ids: dict[str, str]) -> None:
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "idempotency_records" in tables
    indexes = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='idempotency_records'"
        ).fetchall()
    }
    assert "ix_idempotency_records_org_user" in indexes
    assert "ix_idempotency_records_created_at" in indexes
    create_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='idempotency_records'"
    ).fetchone()[0]
    assert "uq_idempotency_records_user_key" in create_sql

    p_ver = conn.execute(
        "SELECT version FROM portfolios WHERE id = ?", (ids["portfolio_id"],)
    ).fetchone()[0]
    h_ver, h_obs = conn.execute(
        "SELECT version, price_observed_at FROM holdings WHERE portfolio_id = ?",
        (ids["portfolio_id"],),
    ).fetchone()
    a_obs = conn.execute("SELECT price_observed_at FROM assets WHERE ticker = 'GGAL'").fetchone()[0]
    assert p_ver == 1
    assert h_ver == 1
    assert h_obs is None
    assert a_obs is None


def _assert_006_clean_sqlite(conn: sqlite3.Connection) -> None:
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "idempotency_records" not in tables
    p_cols = {r[1] for r in conn.execute("PRAGMA table_info(portfolios)").fetchall()}
    h_cols = {r[1] for r in conn.execute("PRAGMA table_info(holdings)").fetchall()}
    a_cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)").fetchall()}
    assert "version" not in p_cols
    assert "version" not in h_cols and "price_observed_at" not in h_cols
    assert "price_observed_at" not in a_cols


def test_migration_007_sqlite_roundtrip_with_existing_rows(tmp_path: Path) -> None:
    """006 -> 007 -> 006 -> 007 preserves existing rows and passes alembic check on SQLite."""
    db_path = tmp_path / "mig_007.db"
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")

    alembic_command.upgrade(cfg, REV_006)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        ids = _seed_006_rows_sqlite(conn)

    alembic_command.upgrade(cfg, REV_007)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        _assert_007_sqlite(conn, ids)

    alembic_command.downgrade(cfg, REV_006)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        _assert_006_clean_sqlite(conn)

    alembic_command.upgrade(cfg, REV_007)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        _assert_007_sqlite(conn, ids)

    alembic_command.upgrade(cfg, "head")
    alembic_command.check(cfg)


@contextlib.contextmanager
def _disposable_pg_db(prefix: str) -> Iterator[tuple[Config, str]]:
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    assert raw_url, "TEST_DATABASE_URL must be set for postgres_only tests"
    parsed = make_url(raw_url)
    temp_db = f"{prefix}_{uuid.uuid4().hex[:8]}_test"
    admin_dsn = parsed.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    target_dsn = parsed.set(drivername="postgresql", database=temp_db).render_as_string(
        hide_password=False
    )
    async_url = parsed.set(drivername="postgresql+asyncpg", database=temp_db).render_as_string(
        hide_password=False
    )

    async def _admin(stmt: str) -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(stmt)
        finally:
            await conn.close()

    asyncio.run(_admin(f'CREATE DATABASE "{temp_db}"'))
    try:
        cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))
        yield cfg, target_dsn
    finally:
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)'))


@pytest.mark.postgres_only
def test_migration_007_postgres_roundtrip_with_existing_rows() -> None:
    """006 -> 007 -> 006 -> 007 preserves existing rows and passes alembic check on PostgreSQL."""

    async def _seed(dsn: str) -> dict[str, str]:
        now = datetime.now(UTC)
        user_id = str(uuid.uuid4())
        portfolio_id = str(uuid.uuid4())
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "INSERT INTO users (id, email, hashed_password, full_name, is_active, role, "
                "investor_profile, created_at, updated_at) "
                "VALUES ($1, $2, 'hash', 'Mig007 User', true, 'TRADER', 'MODERATE', $3, $3)",
                user_id,
                f"m007_{user_id[:8]}@investai.test",
                now,
            )
            await conn.execute(
                "INSERT INTO assets (ticker, name, asset_type, currency, sector, market, price_unit) "
                "VALUES ('GGAL', 'Galicia', 'EQUITY', 'ARS', 'FINANCIAL_SERVICES', 'BYMA', 1)"
            )
            await conn.execute(
                "INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, "
                "cash_balance_usd, updated_at) "
                "VALUES ($1, $2, 'Mig007 Portfolio', 'MODERATE', 10000, 0, $3)",
                portfolio_id,
                user_id,
                now,
            )
            await conn.execute(
                "INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, "
                "current_price, price_scale_unverified) "
                "VALUES ($1, 'GGAL', 10, 5000, 5100, false)",
                portfolio_id,
            )
        finally:
            await conn.close()
        return {"user_id": user_id, "portfolio_id": portfolio_id}

    async def _assert_007(dsn: str, ids: dict[str, str]) -> None:
        conn = await asyncpg.connect(dsn)
        try:
            assert (
                await conn.fetchval("SELECT to_regclass('public.idempotency_records')") is not None
            )
            con_names = {
                r["conname"]
                for r in await conn.fetch(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'public.idempotency_records'::regclass"
                )
            }
            idx_names = {
                r["indexname"]
                for r in await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE tablename = 'idempotency_records'"
                )
            }
            assert "uq_idempotency_records_user_key" in con_names
            assert "ix_idempotency_records_org_user" in idx_names
            assert "ix_idempotency_records_created_at" in idx_names
            assert (
                await conn.fetchval(
                    "SELECT version FROM portfolios WHERE id = $1", ids["portfolio_id"]
                )
                == 1
            )
            h_row = await conn.fetchrow(
                "SELECT version, price_observed_at FROM holdings WHERE portfolio_id = $1",
                ids["portfolio_id"],
            )
            assert h_row["version"] == 1
            assert h_row["price_observed_at"] is None
            assert (
                await conn.fetchval("SELECT price_observed_at FROM assets WHERE ticker = 'GGAL'")
                is None
            )
        finally:
            await conn.close()

    async def _assert_006(dsn: str) -> None:
        conn = await asyncpg.connect(dsn)
        try:
            assert await conn.fetchval("SELECT to_regclass('public.idempotency_records')") is None
            cols = {
                (r["table_name"], r["column_name"])
                for r in await conn.fetch(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            }
            assert ("portfolios", "version") not in cols
            assert ("holdings", "version") not in cols
            assert ("holdings", "price_observed_at") not in cols
            assert ("assets", "price_observed_at") not in cols
        finally:
            await conn.close()

    with _disposable_pg_db("investai_m007") as (cfg, dsn):
        alembic_command.upgrade(cfg, REV_006)
        ids = asyncio.run(_seed(dsn))

        alembic_command.upgrade(cfg, REV_007)
        asyncio.run(_assert_007(dsn, ids))

        alembic_command.downgrade(cfg, REV_006)
        asyncio.run(_assert_006(dsn))

        alembic_command.upgrade(cfg, REV_007)
        asyncio.run(_assert_007(dsn, ids))

        alembic_command.upgrade(cfg, "head")
        alembic_command.check(cfg)


# ---------------------------------------------------------------------------
# Helpers for §2.2 - §2.4 tests (SQLite + PostgreSQL real-commit races)
# ---------------------------------------------------------------------------

_OPEN_UTC = datetime(2026, 12, 22, 17, 0, 0, tzinfo=UTC)  # 14:00 ART (BYMA open)
_RACE_TIMEOUT_SECONDS = 15


def _seed_live_quote(
    monkeypatch: pytest.MonkeyPatch,
    prices: dict[str, float],
    *,
    observed_at: datetime = _OPEN_UTC,
    fx_ccl: float | None = 1500.0,
) -> None:
    from app.domain.services.data_freshness import FreshnessPolicy
    from app.domain.services.market_data_provider import PublicMarket10YProvider

    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: observed_at))
    monkeypatch.setattr(PublicMarket10YProvider, "FRESHNESS_POLICY", FreshnessPolicy())
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            t.upper(): {
                "price": px,
                "previous_close": px,
                "source": "YAHOO_LIVE",
                "observed_at": observed_at.isoformat(),
                "market_time": observed_at.isoformat(),
            }
            for t, px in prices.items()
        },
    )
    if fx_ccl is not None:
        monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (fx_ccl, fx_ccl - 50.0))
        monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", observed_at)


async def _wait_blocked_or_done(
    engine: sa.ext.asyncio.AsyncEngine, pid: int, task: asyncio.Task[Any]
) -> None:
    query = sa.text("SELECT cardinality(pg_blocking_pids(:pid)) > 0")
    async with asyncio.timeout(_RACE_TIMEOUT_SECONDS), engine.connect() as observer:
        while not task.done():
            if (await observer.execute(query, {"pid": pid})).scalar_one():
                return


async def _backend_pid(session: AsyncSession) -> int:
    return int((await session.execute(sa.select(sa.func.pg_backend_pid()))).scalar_one())


async def _run_committed(session: AsyncSession, op: Any) -> Any:
    try:
        res = await op(session)
        await session.commit()
        return res
    except Exception:
        await session.rollback()
        raise


@contextlib.asynccontextmanager
async def _real_commit_http_client(
    sessions: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        async with sessions() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    main_module.app.dependency_overrides[deps_module.get_db_session] = _override_db
    transport = httpx.ASGITransport(app=main_module.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        main_module.app.dependency_overrides.pop(deps_module.get_db_session, None)


# ---------------------------------------------------------------------------
# §2.2 Idempotency unit & API tests (Criteria 4, 5, 6 + hash + header)
# ---------------------------------------------------------------------------


def test_request_hash_canonicalization_rules() -> None:
    """request_hash normalizes tickers, 8dp Decimals, MARKET price=None, excludes order currency."""
    from app.api.v1.endpoints.orders import OrderCreateRequest
    from app.schemas.portfolio import HoldingCreate, PortfolioCreate
    from app.schemas.risk import RebalanceRequest, TargetAllocationInput
    from app.services.idempotency_service import (
        hash_order_create,
        hash_portfolio_create,
        hash_rebalance_request,
    )

    # Order: MARKET ignores price, currency is excluded, ticker uppercased
    o1 = OrderCreateRequest(
        portfolio_id="p-1",
        ticker="ggal",
        side="BUY",
        order_type="MARKET",
        quantity=10,
        price=Decimal("5000.0"),
        currency="ARS",
        justification="test",
    )
    o2 = OrderCreateRequest(
        portfolio_id="p-1",
        ticker="GGAL",
        side="BUY",
        order_type="MARKET",
        quantity=10,
        price=None,
        currency="USD",
        justification="test",
    )
    assert hash_order_create(o1) == hash_order_create(o2)

    # Order: LIMIT price difference changes hash; 8dp trailing zeroes match
    ol1 = OrderCreateRequest(
        portfolio_id="p-1",
        ticker="GGAL",
        side="BUY",
        order_type="LIMIT",
        quantity=10,
        price=Decimal("100.5"),
    )
    ol2 = OrderCreateRequest(
        portfolio_id="p-1",
        ticker="GGAL",
        side="BUY",
        order_type="LIMIT",
        quantity=10,
        price=Decimal("100.50000000"),
    )
    ol3 = OrderCreateRequest(
        portfolio_id="p-1",
        ticker="GGAL",
        side="BUY",
        order_type="LIMIT",
        quantity=20,
        price=Decimal("100.50"),
    )
    assert hash_order_create(ol1) == hash_order_create(ol2)
    assert hash_order_create(ol1) != hash_order_create(ol3)

    # Portfolio: list order preserved, Decimals quantized to 8dp
    p1 = PortfolioCreate(
        name="Alpha",
        cash_balance_ars=Decimal("1000"),
        holdings=[
            HoldingCreate(ticker="ggal", quantity=Decimal("10"), average_buy_price=Decimal("50")),
            HoldingCreate(ticker="ypfd", quantity=Decimal("5"), average_buy_price=Decimal("100")),
        ],
    )
    p2 = PortfolioCreate(
        name="Alpha",
        cash_balance_ars=Decimal("1000.00000000"),
        holdings=[
            HoldingCreate(
                ticker="GGAL", quantity=Decimal("10.00"), average_buy_price=Decimal("50.0")
            ),
            HoldingCreate(
                ticker="YPFD", quantity=Decimal("5.0"), average_buy_price=Decimal("100.000")
            ),
        ],
    )
    p_reordered = PortfolioCreate(
        name="Alpha",
        cash_balance_ars=Decimal("1000"),
        holdings=[
            HoldingCreate(ticker="YPFD", quantity=Decimal("5"), average_buy_price=Decimal("100")),
            HoldingCreate(ticker="GGAL", quantity=Decimal("10"), average_buy_price=Decimal("50")),
        ],
    )
    assert hash_portfolio_create(p1) == hash_portfolio_create(p2)
    assert hash_portfolio_create(p1) != hash_portfolio_create(p_reordered)

    # Rebalance: portfolio_id and RebalanceRequest fields
    r1 = RebalanceRequest(
        targets=[TargetAllocationInput(ticker="ggal", target_weight=Decimal("50.0"))],
        include_hold=False,
    )
    r2 = RebalanceRequest(
        targets=[TargetAllocationInput(ticker="GGAL", target_weight=Decimal("50.00000000"))],
        include_hold=False,
    )
    assert hash_rebalance_request("p-1", r1) == hash_rebalance_request("p-1", r2)
    assert hash_rebalance_request("p-1", r1) != hash_rebalance_request("p-2", r2)


async def test_idempotency_key_header_validation_and_dry_run_no_storage(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed Idempotency-Key returns 422 everywhere; dry_run=True validates but never stores."""
    from app.models.idempotency import IdempotencyRecordModel

    _seed_live_quote(monkeypatch, {"GGAL": 5000.0})
    _, headers = await _create_trader(session_factory, prefix="hdrval")

    # Too short (<8) and invalid chars -> 422 on POST /portfolios
    for bad_key in ("short", "bad key!", "a" * 65):
        res = await async_client.post(
            "/api/v1/portfolios",
            headers={**headers, "Idempotency-Key": bad_key},
            json={"name": "Bad Key"},
        )
        assert res.status_code == 422

    # Valid portfolio creation without key
    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Dry Run Target", "cash_balance_ars": "100000"},
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]

    # Bad key on POST /orders -> 422
    bad_ord = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "bad!"},
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 1,
        },
    )
    assert bad_ord.status_code == 422

    # Bad key on rebalance dry_run=true -> 422
    bad_dry = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true",
        headers={**headers, "Idempotency-Key": "short"},
        json={"strategy": "EQUAL_WEIGHT"},
    )
    assert bad_dry.status_code == 422

    # Valid key on rebalance dry_run=true -> 200 and nothing stored in idempotency_records
    ok_dry = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true",
        headers={**headers, "Idempotency-Key": "dry-run-key-0001"},
        json={"strategy": "EQUAL_WEIGHT"},
    )
    assert ok_dry.status_code == 200
    async with session_factory() as session:
        count = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(IdempotencyRecordModel)
                .where(IdempotencyRecordModel.idempotency_key == "dry-run-key-0001")
            )
        ).scalar_one()
    assert count == 0


async def test_criterion_4_key_reuse_returns_422_and_other_user_succeeds(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same user reusing key with changed quantity or different scope gets 422; other user gets 201."""
    _seed_live_quote(monkeypatch, {"GGAL": 5000.0})
    _, headers_a = await _create_trader(session_factory, prefix="reuse_a")
    _, headers_b = await _create_trader(session_factory, prefix="reuse_b")

    # User A creates portfolio with key-port-0001
    p_a = await async_client.post(
        "/api/v1/portfolios",
        headers={**headers_a, "Idempotency-Key": "reuse-port-0001"},
        json={"name": "User A Portfolio", "cash_balance_ars": "200000"},
    )
    assert p_a.status_code == 201
    pid_a = p_a.json()["id"]

    # Reusing key-port-0001 on POST /orders -> 422 with exact detail
    cross_scope = await async_client.post(
        "/api/v1/orders",
        headers={**headers_a, "Idempotency-Key": "reuse-port-0001"},
        json={
            "portfolio_id": pid_a,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        },
    )
    assert cross_scope.status_code == 422
    assert "La Idempotency-Key ya se usó para otra operación." in cross_scope.text

    # User A creates order with quantity=10 and key reuse-ord-0001
    ord_1 = await async_client.post(
        "/api/v1/orders",
        headers={**headers_a, "Idempotency-Key": "reuse-ord-0001"},
        json={
            "portfolio_id": pid_a,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        },
    )
    assert ord_1.status_code == 201

    # Same key with quantity=20 -> 422 with exact detail
    ord_diff = await async_client.post(
        "/api/v1/orders",
        headers={**headers_a, "Idempotency-Key": "reuse-ord-0001"},
        json={
            "portfolio_id": pid_a,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 20,
        },
    )
    assert ord_diff.status_code == 422
    assert "La Idempotency-Key ya se usó para otra operación." in ord_diff.text

    # User B using the exact same keys -> 201
    p_b = await async_client.post(
        "/api/v1/portfolios",
        headers={**headers_b, "Idempotency-Key": "reuse-port-0001"},
        json={"name": "User B Portfolio", "cash_balance_ars": "200000"},
    )
    assert p_b.status_code == 201
    ord_b = await async_client.post(
        "/api/v1/orders",
        headers={**headers_b, "Idempotency-Key": "reuse-ord-0001"},
        json={
            "portfolio_id": p_b.json()["id"],
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        },
    )
    assert ord_b.status_code == 201
    assert ord_b.json()["id"] != ord_1.json()["id"]


async def test_criterion_5_error_rolls_back_key_and_allows_retry(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """409 or 422 leaves no idempotency record; retrying with fixed cause succeeds with 201."""
    from app.domain.services.market_data_provider import PublicMarket10YProvider
    from app.models.idempotency import IdempotencyRecordModel

    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    _, headers = await _create_trader(session_factory, prefix="retry")

    # 1. 422 on POST /portfolios (unknown ticker without asset_type) leaves no record
    bad_p = await async_client.post(
        "/api/v1/portfolios",
        headers={**headers, "Idempotency-Key": "retry-port-422-01"},
        json={
            "name": "Retry Portfolio",
            "holdings": [{"ticker": "ZZZNOASSET", "quantity": "10"}],
        },
    )
    assert bad_p.status_code == 422
    async with session_factory() as session:
        cnt = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(IdempotencyRecordModel)
                .where(IdempotencyRecordModel.idempotency_key == "retry-port-422-01")
            )
        ).scalar_one()
    assert cnt == 0

    # Retrying with same key and valid asset_type -> 201
    ok_p = await async_client.post(
        "/api/v1/portfolios",
        headers={**headers, "Idempotency-Key": "retry-port-422-01"},
        json={
            "name": "Retry Portfolio",
            "holdings": [{"ticker": "GGAL", "quantity": "10"}],
        },
    )
    assert ok_p.status_code == 201
    pid = ok_p.json()["id"]

    # 2. 409 on POST /orders (no real quote) leaves no record
    bad_o = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "retry-ord-409-01"},
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 5,
        },
    )
    assert bad_o.status_code == 409
    async with session_factory() as session:
        cnt = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(IdempotencyRecordModel)
                .where(IdempotencyRecordModel.idempotency_key == "retry-ord-409-01")
            )
        ).scalar_one()
    assert cnt == 0

    # Seed real quote and retry with same key -> 201
    _seed_live_quote(monkeypatch, {"GGAL": 5000.0})
    ok_o = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "retry-ord-409-01"},
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 5,
        },
    )
    assert ok_o.status_code == 201
    async with session_factory() as session:
        stored_count = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(IdempotencyRecordModel)
                .where(
                    IdempotencyRecordModel.idempotency_key.in_(
                        ["retry-port-422-01", "retry-ord-409-01"]
                    )
                )
            )
        ).scalar_one()
    assert stored_count == 2


async def test_criterion_6_late_replay_returns_original_response_and_deleted_portfolio_returns_404(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeating POST /orders after execution returns original 201 payload; deleted portfolio -> 404."""
    from app.models.rebalance_order import RebalanceOrderModel

    _seed_live_quote(monkeypatch, {"GGAL": 5000.0})
    _, headers = await _create_trader(session_factory, prefix="late")

    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Late Replay", "cash_balance_ars": "200000"},
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]

    body = {
        "portfolio_id": pid,
        "ticker": "GGAL",
        "side": "BUY",
        "order_type": "MARKET",
        "quantity": 5,
    }
    first = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "late-ord-key-0001"},
        json=body,
    )
    assert first.status_code == 201
    first_data = first.json()
    assert first_data["status"] == "CREATED"

    exec_res = await async_client.post(
        f"/api/v1/orders/{first_data['id']}/execute", headers=headers
    )
    assert exec_res.status_code == 200
    assert exec_res.json()["status"] == "EXECUTED"

    # Replay returns exact original 201 payload (status=CREATED) and creates no new order
    replay = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "late-ord-key-0001"},
        json=body,
    )
    assert replay.status_code == 201
    assert replay.json() == first_data

    async with session_factory() as session:
        order_count = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(RebalanceOrderModel)
                .where(RebalanceOrderModel.portfolio_id == pid)
            )
        ).scalar_one()
    assert order_count == 1

    # Also test rebalance early return (empty holdings / domain_targets) saves idempotency record
    empty_p = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Empty Rebal", "cash_balance_ars": "1000"},
    )
    empty_pid = empty_p.json()["id"]
    r1 = await async_client.post(
        f"/api/v1/portfolios/{empty_pid}/rebalance",
        headers={**headers, "Idempotency-Key": "reb-empty-0001"},
        json={"strategy": "EQUAL_WEIGHT"},
    )
    assert r1.status_code == 200
    r2 = await async_client.post(
        f"/api/v1/portfolios/{empty_pid}/rebalance",
        headers={**headers, "Idempotency-Key": "reb-empty-0001"},
        json={"strategy": "EQUAL_WEIGHT"},
    )
    assert r2.status_code == 200
    assert r2.json() == r1.json()

    # Delete portfolio -> replay returns 404 (portfolio check happens before claim)
    del_res = await async_client.delete(f"/api/v1/portfolios/{pid}", headers=headers)
    assert del_res.status_code == 200
    after_del = await async_client.post(
        "/api/v1/orders",
        headers={**headers, "Idempotency-Key": "late-ord-key-0001"},
        json=body,
    )
    assert after_del.status_code == 404


# ---------------------------------------------------------------------------
# PostgreSQL real-commit concurrency tests (§2.2: Criteria 1, 2, 3 + races)
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_criterion_1_concurrent_post_orders_creates_single_row(
    test_engine: sa.ext.asyncio.AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 1 (PG): 2 concurrent POST /orders with same Idempotency-Key -> both 201, 1 row."""
    from app.models.asset import AssetModel
    from app.models.rebalance_order import RebalanceOrderModel

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker = f"OR{suffix.upper()}"
    _seed_live_quote(monkeypatch, {ticker: 5000.0})

    user = UserModel(
        id=uuid.uuid4(),
        email=f"c1_{suffix}@investai.test",
        hashed_password="unused",
        full_name="C1 Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="C1 Portfolio",
        cash_balance_ars=Decimal("200000"),
    )
    asset = AssetModel(ticker=ticker, name=ticker, asset_type="EQUITY", currency="ARS")
    token = create_access_token(user.id, UserRole.TRADER, email=user.email)
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": f"ord-test-{suffix}"}

    try:
        async with sessions.begin() as session:
            session.add_all([user, asset])
            await session.flush()
            session.add(portfolio)

        body = {
            "portfolio_id": portfolio.id,
            "ticker": ticker,
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        }
        async with _real_commit_http_client(sessions) as client:
            r1, r2 = await asyncio.gather(
                client.post("/api/v1/orders", headers=headers, json=body),
                client.post("/api/v1/orders", headers=headers, json=body),
            )

        assert r1.status_code == 201, r1.text
        assert r2.status_code == 201, r2.text
        assert r1.json()["id"] == r2.json()["id"]

        async with sessions() as session:
            count = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(RebalanceOrderModel)
                    .where(RebalanceOrderModel.portfolio_id == portfolio.id)
                )
            ).scalar_one()
        assert count == 1
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.id == portfolio.id)
            )
            await session.execute(sa.delete(AssetModel).where(AssetModel.ticker == ticker))
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


@pytest.mark.postgres_only
async def test_criterion_2_concurrent_post_portfolios_with_new_asset_creates_single_row(
    test_engine: sa.ext.asyncio.AsyncEngine,
) -> None:
    """Criterion 2 (PG): 2 concurrent POST /portfolios with new ticker -> both 201, 1 portfolio, no 500."""
    from app.models.asset import AssetModel

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    new_ticker = f"NW{suffix.upper()}"
    user = UserModel(
        id=uuid.uuid4(),
        email=f"c2_{suffix}@investai.test",
        hashed_password="unused",
        full_name="C2 Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    token = create_access_token(user.id, UserRole.TRADER, email=user.email)
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": f"port-test-{suffix}"}

    try:
        async with sessions.begin() as session:
            session.add(user)

        body = {
            "name": f"Concurrent Port {suffix}",
            "cash_balance_ars": "50000",
            "holdings": [
                {
                    "ticker": new_ticker,
                    "quantity": "10",
                    "average_buy_price": "100",
                    "current_price": "100",
                    "asset_type": "EQUITY",
                }
            ],
        }
        async with _real_commit_http_client(sessions) as client:
            r1, r2 = await asyncio.gather(
                client.post("/api/v1/portfolios", headers=headers, json=body),
                client.post("/api/v1/portfolios", headers=headers, json=body),
            )

        assert r1.status_code == 201, r1.text
        assert r2.status_code == 201, r2.text
        assert r1.json()["id"] == r2.json()["id"]

        async with sessions() as session:
            port_count = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(PortfolioModel)
                    .where(PortfolioModel.user_id == str(user.id))
                )
            ).scalar_one()
            asset_exists = await session.get(AssetModel, new_ticker)
        assert port_count == 1
        assert asset_exists is not None
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.user_id == str(user.id))
            )
            await session.execute(sa.delete(AssetModel).where(AssetModel.ticker == new_ticker))
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


@pytest.mark.postgres_only
async def test_criterion_3_concurrent_rebalance_dry_run_false_no_duplicate_orders(
    test_engine: sa.ext.asyncio.AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 3 (PG): 2 concurrent POST /rebalance (dry_run=False) -> both 200, identical orders, no duplicates."""
    from app.models.asset import AssetModel
    from app.models.holding import HoldingModel
    from app.models.rebalance_order import RebalanceOrderModel

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker_a = f"RA{suffix[:6].upper()}"
    ticker_b = f"RB{suffix[:6].upper()}"
    _seed_live_quote(monkeypatch, {ticker_a: 100.0, ticker_b: 100.0})

    user = UserModel(
        id=uuid.uuid4(),
        email=f"c3_{suffix}@investai.test",
        hashed_password="unused",
        full_name="C3 Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="C3 Rebalance",
        cash_balance_ars=Decimal("50000"),
    )
    token = create_access_token(user.id, UserRole.TRADER, email=user.email)
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": f"reb-test-{suffix}"}

    try:
        async with sessions.begin() as session:
            session.add_all(
                [
                    user,
                    AssetModel(ticker=ticker_a, name=ticker_a, asset_type="EQUITY", currency="ARS"),
                    AssetModel(ticker=ticker_b, name=ticker_b, asset_type="EQUITY", currency="ARS"),
                ]
            )
            await session.flush()
            session.add(portfolio)
            await session.flush()
            session.add(
                HoldingModel(
                    portfolio_id=portfolio.id,
                    asset_ticker=ticker_a,
                    quantity=Decimal("100"),
                    average_buy_price=Decimal("100"),
                    current_price=Decimal("100"),
                )
            )

        body = {
            "targets": [
                {"ticker": ticker_a, "target_weight": "50.0", "tolerance_band": "1.0"},
                {"ticker": ticker_b, "target_weight": "50.0", "tolerance_band": "1.0"},
            ]
        }
        async with _real_commit_http_client(sessions) as client:
            r1, r2 = await asyncio.gather(
                client.post(
                    f"/api/v1/portfolios/{portfolio.id}/rebalance", headers=headers, json=body
                ),
                client.post(
                    f"/api/v1/portfolios/{portfolio.id}/rebalance", headers=headers, json=body
                ),
            )

        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json()["orders"] == r2.json()["orders"]
        executable_count = sum(1 for o in r1.json()["orders"] if o["is_executable"])
        assert executable_count >= 1

        async with sessions() as session:
            pending_count = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(RebalanceOrderModel)
                    .where(
                        RebalanceOrderModel.portfolio_id == portfolio.id,
                        RebalanceOrderModel.status == "PENDING",
                    )
                )
            ).scalar_one()
        assert pending_count == executable_count
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.id == portfolio.id)
            )
            await session.execute(
                sa.delete(AssetModel).where(AssetModel.ticker.in_([ticker_a, ticker_b]))
            )
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


@pytest.mark.postgres_only
async def test_pg_orders_two_portfolios_same_key_no_deadlock_and_first_fails_second_executes(
    test_engine: sa.ext.asyncio.AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    PG races (§4):
    1. POST /orders on two portfolios with the same key simultaneously -> one 201, one 422, no deadlock.
    2. First submit claims key then rolls back while second waits -> second acquires key and succeeds.
    """
    from app.api.v1.endpoints.orders import OrderCreateRequest, create_order
    from app.models.asset import AssetModel
    from app.models.rebalance_order import RebalanceOrderModel
    from fastapi import HTTPException

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker = f"RC{suffix.upper()}"
    _seed_live_quote(monkeypatch, {ticker: 5000.0})

    user = UserModel(
        id=uuid.uuid4(),
        email=f"race_{suffix}@investai.test",
        hashed_password="unused",
        full_name="Race Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    p1 = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="Race P1",
        cash_balance_ars=Decimal("100000"),
    )
    p2 = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="Race P2",
        cash_balance_ars=Decimal("100000"),
    )
    asset = AssetModel(ticker=ticker, name=ticker, asset_type="EQUITY", currency="ARS")

    try:
        async with sessions.begin() as session:
            session.add_all([user, asset])
            await session.flush()
            session.add_all([p1, p2])

        # 1. Deterministic overlap: p1 claims key (uncommitted), p2 waits on idempotency_records,
        # p1 commits -> p2 wakes up and raises 422 without deadlock.
        key_two_ports = f"twoports-{suffix}"
        req_p1 = OrderCreateRequest(
            portfolio_id=p1.id, ticker=ticker, side="BUY", order_type="MARKET", quantity=5
        )
        req_p2 = OrderCreateRequest(
            portfolio_id=p2.id, ticker=ticker, side="BUY", order_type="MARKET", quantity=5
        )
        async with sessions() as session_a, sessions() as session_b:
            res_a = await create_order(req_p1, user, session_a, idempotency_key=key_two_ports)
            pid_b = await _backend_pid(session_b)
            task_b = asyncio.create_task(
                _run_committed(
                    session_b,
                    lambda db: create_order(req_p2, user, db, idempotency_key=key_two_ports),
                )
            )
            try:
                await _wait_blocked_or_done(test_engine, pid_b, task_b)
                await session_a.commit()
                async with asyncio.timeout(_RACE_TIMEOUT_SECONDS):
                    outcome_b = (await asyncio.gather(task_b, return_exceptions=True))[0]
            finally:
                if not task_b.done():
                    task_b.cancel()
                    await asyncio.gather(task_b, return_exceptions=True)

        assert res_a.portfolio_id == p1.id
        assert isinstance(outcome_b, HTTPException), outcome_b
        assert outcome_b.status_code == 422

        # 2. First submit claims key then rolls back while second waits -> second executes cleanly.
        key_rollback = f"rollback-{suffix}"
        async with sessions() as session_a, sessions() as session_b:
            await create_order(req_p1, user, session_a, idempotency_key=key_rollback)
            pid_b = await _backend_pid(session_b)
            task_b = asyncio.create_task(
                _run_committed(
                    session_b,
                    lambda db: create_order(req_p1, user, db, idempotency_key=key_rollback),
                )
            )
            try:
                await _wait_blocked_or_done(test_engine, pid_b, task_b)
                await session_a.rollback()
                async with asyncio.timeout(_RACE_TIMEOUT_SECONDS):
                    outcome_b2 = (await asyncio.gather(task_b, return_exceptions=True))[0]
            finally:
                if not task_b.done():
                    task_b.cancel()
                    await asyncio.gather(task_b, return_exceptions=True)

        assert not isinstance(outcome_b2, BaseException), outcome_b2
        assert outcome_b2.portfolio_id == p1.id

        async with sessions() as session:
            total_orders = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(RebalanceOrderModel)
                    .where(RebalanceOrderModel.portfolio_id.in_([p1.id, p2.id]))
                )
            ).scalar_one()
        assert total_orders == 2
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.id.in_([p1.id, p2.id]))
            )
            await session.execute(sa.delete(AssetModel).where(AssetModel.ticker == ticker))
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


# ---------------------------------------------------------------------------
# §2.3 Optimistic version control on holdings and portfolio (§2.3, Criterion 7)
# ---------------------------------------------------------------------------


async def test_criterion_7_holdings_versioning_and_non_incrementing_paths(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Criterion 7:
    - Create GGAL (version=1) -> update with expected_version=1 -> 201 (version=2)
    - Repeat with expected_version=1 or without it -> 409 with exact detail, quantity unchanged
    - Non-existent ticker with expected_version -> 409 with exact detail
    - Order settlement brings GGAL to version=3; MarketPriceSync keeps version=3
    - Cash movements and PATCH /portfolios do not increment portfolio.version; DELETE holding does
    - PortfolioListItemResponse, PortfolioResponse, HoldingResponse all expose version
    """
    from app.services.market_price_sync import MarketPriceSync

    _seed_live_quote(monkeypatch, {"GGAL": 5100.0})
    _, headers = await _create_trader(session_factory, prefix="ver")

    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Versioned Portfolio", "cash_balance_ars": "200000"},
    )
    assert p_res.status_code == 201
    p_data = p_res.json()
    pid = p_data["id"]
    assert p_data["version"] == 1

    # List endpoint also exposes version
    list_res = await async_client.get("/api/v1/portfolios", headers=headers)
    assert list_res.status_code == 200
    card = next(item for item in list_res.json() if item["id"] == pid)
    assert card["version"] == 1

    # Non-existent holding + expected_version -> 409 with exact detail
    missing_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "YPFD",
            "quantity": "5",
            "average_buy_price": "20000",
            "current_price": "20000",
            "expected_version": 1,
        },
    )
    assert missing_res.status_code == 409
    assert (
        "La posición 'YPFD' ya no existe en la cartera (se esperaba versión 1)." in missing_res.text
    )

    # Create GGAL (version=1; portfolio.version -> 2)
    c_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "GGAL",
            "quantity": "10",
            "average_buy_price": "5000",
            "current_price": "5000",
        },
    )
    assert c_res.status_code == 201
    assert c_res.json()["version"] == 1
    holding_id = c_res.json()["id"]

    # Update GGAL with expected_version=1 -> 201 (holding.version=2; portfolio.version -> 3)
    u_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "GGAL",
            "quantity": "15",
            "average_buy_price": "5050",
            "current_price": "5050",
            "expected_version": 1,
        },
    )
    assert u_res.status_code == 201
    assert u_res.json()["version"] == 2

    # Repeat with stale expected_version=1 -> 409, quantity unchanged
    stale_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "GGAL",
            "quantity": "99",
            "average_buy_price": "5050",
            "current_price": "5050",
            "expected_version": 1,
        },
    )
    assert stale_res.status_code == 409
    assert (
        "Conflicto de versión en 'GGAL': esperada 1, actual 2. "
        "Recargue la cartera antes de reintentar." in stale_res.text
    )

    # Repeat without expected_version -> 409, quantity unchanged
    no_ver_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "GGAL",
            "quantity": "99",
            "average_buy_price": "5050",
            "current_price": "5050",
        },
    )
    assert no_ver_res.status_code == 409
    assert (
        "La posición 'GGAL' ya existe (versión 2). "
        "Envíe expected_version para actualizarla sin pisar cambios concurrentes."
        in no_ver_res.text
    )

    detail_before_exec = (
        await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)
    ).json()
    assert detail_before_exec["version"] == 3
    assert Decimal(str(detail_before_exec["holdings"][0]["quantity"])) == Decimal("15")

    # Execute BUY order on GGAL -> holding.version=3, portfolio.version=4
    ord_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 5,
        },
    )
    assert ord_res.status_code == 201
    exec_res = await async_client.post(
        f"/api/v1/orders/{ord_res.json()['id']}/execute", headers=headers
    )
    assert exec_res.status_code == 200

    detail_after_exec = (
        await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)
    ).json()
    assert detail_after_exec["version"] == 4
    assert detail_after_exec["holdings"][0]["version"] == 3

    # MarketPriceSync does NOT increment holding.version or portfolio.version
    sync = MarketPriceSync(session_factory)
    await sync.persist(
        {
            "GGAL": {
                "price": 5250.0,
                "previous_close": 5100.0,
                "source": "YAHOO_LIVE",
                "observed_at": "2026-12-26T15:05:00+00:00",
            }
        }
    )

    # Cash movement and PATCH /portfolios/{id} do NOT increment portfolio.version
    cm_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/cash-movements",
        headers={**headers, "Idempotency-Key": "ver-cash-mov-001"},
        json={"currency": "ARS", "direction": "DEPOSIT", "amount": "1000"},
    )
    assert cm_res.status_code == 200
    assert cm_res.json()["version"] == 4

    patch_res = await async_client.patch(
        f"/api/v1/portfolios/{pid}",
        headers=headers,
        json={"name": "Renamed Versioned"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["version"] == 4
    assert patch_res.json()["holdings"][0]["version"] == 3

    # DELETE holding increments portfolio.version (4 -> 5)
    del_res = await async_client.delete(
        f"/api/v1/portfolios/{pid}/holdings/{holding_id}", headers=headers
    )
    assert del_res.status_code == 200
    detail_after_del = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert detail_after_del["version"] == 5


async def test_upload_expected_version_409_and_portfolio_create_rejects_expected_version(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """
    §2.3 & §4:
    - PortfolioCreate.holdings rejects expected_version with 422.
    - POST /portfolios/{id}/upload?expected_version=X returns 409 on mismatch and increments on match.
    - POST /ingestion/upload-report increments holding and portfolio version.
    """
    _, headers = await _create_trader(session_factory, prefix="uplver")

    # PortfolioCreate.holdings uses HoldingCreate (extra='forbid') -> rejects expected_version
    bad_create = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Reject Expected Version",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "5000",
                    "current_price": "5000",
                    "expected_version": 1,
                }
            ],
        },
    )
    assert bad_create.status_code == 422

    # Create valid portfolio with GGAL (portfolio.version=1, holding.version=1)
    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Upload Versioned",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "5000",
                    "current_price": "5000",
                }
            ],
        },
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]

    csv_bytes = b"ticker,quantity,average_buy_price,current_price\nGGAL,20,5100,5200\n"

    # Upload with mismatched expected_version=99 -> 409 with exact detail
    bad_upload = await async_client.post(
        f"/api/v1/portfolios/{pid}/upload?expected_version=99",
        headers=headers,
        files={"file": ("holdings.csv", csv_bytes, "text/csv")},
    )
    assert bad_upload.status_code == 409
    assert "Conflicto de versión en la cartera: esperada 99, actual 1." in bad_upload.text

    # Upload with matching expected_version=1 -> 200; portfolio.version=2, holding.version=2
    ok_upload = await async_client.post(
        f"/api/v1/portfolios/{pid}/upload?expected_version=1",
        headers=headers,
        files={"file": ("holdings.csv", csv_bytes, "text/csv")},
    )
    assert ok_upload.status_code == 200
    d1 = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert d1["version"] == 2
    assert d1["holdings"][0]["version"] == 2

    # Ingestion upload-report increments portfolio.version=3 and holding.version=3
    csv_ing = b"Ticker,Cantidad,PrecioCompra,Moneda\nGGAL,30,5200,ARS\n"
    ing_res = await async_client.post(
        "/api/v1/ingestion/upload-report",
        headers=headers,
        data={"portfolio_id": pid, "mode": "MERGE"},
        files={"file": ("report.csv", csv_ing, "text/csv")},
    )
    assert ing_res.status_code == 200
    d2 = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert d2["version"] == 3
    assert d2["holdings"][0]["version"] == 3


# ---------------------------------------------------------------------------
# §2.4 Monotonic market prices (Criteria 8, 9, 10, 11 + _as_utc + PG races)
# ---------------------------------------------------------------------------


def test_as_utc_helper_normalizes_naive_and_offset_datetimes() -> None:
    """_as_utc treats naive timestamps from SQLite as UTC and converts offset-aware to UTC."""
    from datetime import timedelta, timezone

    from app.services.market_price_sync import _as_utc

    assert _as_utc(None) is None

    naive = datetime(2026, 12, 26, 15, 5, 0)
    assert _as_utc(naive) == datetime(2026, 12, 26, 15, 5, 0, tzinfo=UTC)

    art_tz = timezone(timedelta(hours=-3))
    art_dt = datetime(2026, 12, 26, 12, 5, 0, tzinfo=art_tz)
    assert _as_utc(art_dt) == datetime(2026, 12, 26, 15, 5, 0, tzinfo=UTC)


async def test_criterion_8_older_price_does_not_overwrite_newer_leader_and_taskiq(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Criterion 8:
    - Save GGAL=5500 at 15:05Z -> returns 1
    - Save GGAL=5400 at 15:00Z -> returns 0; holding and metrics_payload stay 5500
    - Repeat 5500 at 15:05Z -> returns 0
    - Save 5510 at 15:06Z -> returns 1; both advance
    - Same price 5510 at 15:07Z -> returns 0 and advances asset.price_observed_at to 15:07Z
    - Missing/naive observed_at is skipped with warning
    - Taskiq persist_cached_market_prices respects monotonicity against older Redis snapshot
    """
    from app.domain.ports.market_state_store import MarketSnapshot
    from app.infrastructure.cache.codec import encode_snapshot
    from app.infrastructure.cache.redis_market_state import SNAPSHOT_KEY
    from app.infrastructure.tasks.dependencies import get_task_db_session, get_task_redis
    from app.infrastructure.tasks.market_tasks import persist_cached_market_prices
    from app.models.asset import AssetModel
    from app.models.holding import HoldingModel
    from app.services.market_price_sync import MarketPriceSync, _as_utc
    from taskiq import InMemoryBroker

    user, _ = await _create_trader(session_factory, prefix="mono")
    ticker = f"MN{uuid.uuid4().hex[:6].upper()}"
    pid = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker=ticker,
                name=ticker,
                asset_type="EQUITY",
                currency="ARS",
                metrics_payload={"current_price": 100.0},
            )
        )
        session.add(PortfolioModel(id=pid, user_id=str(user.id), name="Mono Portfolio"))
        await session.flush()
        holding = HoldingModel(
            portfolio_id=pid,
            asset_ticker=ticker,
            quantity=Decimal("10"),
            average_buy_price=Decimal("4000"),
            current_price=Decimal("4000"),
        )
        session.add(holding)
        await session.commit()
        hid = holding.id

    sync = MarketPriceSync(session_factory)
    t_1500 = datetime(2026, 12, 26, 15, 0, 0, tzinfo=UTC)
    t_1505 = datetime(2026, 12, 26, 15, 5, 0, tzinfo=UTC)
    t_1506 = datetime(2026, 12, 26, 15, 6, 0, tzinfo=UTC)
    t_1507 = datetime(2026, 12, 26, 15, 7, 0, tzinfo=UTC)

    # 1. Missing or naive observed_at -> skipped with warning, returns 0
    caplog.clear()
    assert await sync.persist({ticker: {"price": 5500.0, "source": "YAHOO_LIVE"}}) == 0
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5500.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": "2026-12-26T15:05:00",
                }
            }
        )
        == 0
    )
    assert any(r.levelname == "WARNING" for r in caplog.records)

    # 2. Save 5500 at 15:05Z -> 1
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5500.0,
                    "previous_close": 5400.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_1505.isoformat(),
                }
            }
        )
        == 1
    )

    # 3. Older snapshot 5400 at 15:00Z -> 0; holding and asset remain 5500 @ 15:05Z
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5400.0,
                    "previous_close": 5300.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_1500.isoformat(),
                }
            }
        )
        == 0
    )
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        a = await session.get(AssetModel, ticker)
        assert h is not None and a is not None
        assert h.current_price == Decimal("5500.00000000")
        assert _as_utc(h.price_observed_at) == t_1505
        assert (a.metrics_payload or {})["current_price"] == 5500.0
        assert _as_utc(a.price_observed_at) == t_1505

    # 4. Repeat 5500 at 15:05Z -> 0
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5500.0,
                    "previous_close": 5400.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_1505.isoformat(),
                }
            }
        )
        == 0
    )

    # 5. Newer 5510 at 15:06Z -> 1; advances both
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5510.0,
                    "previous_close": 5400.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_1506.isoformat(),
                }
            }
        )
        == 1
    )
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        a = await session.get(AssetModel, ticker)
        assert h is not None and a is not None
        assert h.current_price == Decimal("5510.00000000")
        assert _as_utc(h.price_observed_at) == t_1506
        assert (a.metrics_payload or {})["current_price"] == 5510.0
        assert _as_utc(a.price_observed_at) == t_1506

    # 6. Same price 5510 at 15:07Z -> returns 0, but commits asset.price_observed_at = 15:07Z
    assert (
        await sync.persist(
            {
                ticker: {
                    "price": 5510.0,
                    "previous_close": 5400.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_1507.isoformat(),
                }
            }
        )
        == 0
    )
    async with session_factory() as session:
        a = await session.get(AssetModel, ticker)
        assert a is not None
        assert _as_utc(a.price_observed_at) == t_1507

    # 7. Taskiq persist_cached_market_prices with older Redis snapshot (15:00Z) writes 0
    class _FakeRedis:
        def __init__(self, initial: dict[str, bytes]) -> None:
            self._store = dict(initial)

        async def get(self, key: str) -> bytes | None:
            return self._store.get(key)

        async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
            if nx and key in self._store:
                return False
            self._store[key] = value.encode() if isinstance(value, str) else value
            return True

        async def delete(self, *keys: str) -> int:
            removed = 0
            for k in keys:
                if k in self._store:
                    del self._store[k]
                    removed += 1
            return removed

        async def eval(self, _script: str, _numkeys: int, key: str, expected: str) -> int:
            current = self._store.get(key)
            expected_bytes = expected.encode() if isinstance(expected, str) else expected
            if current == expected_bytes:
                del self._store[key]
                return 1
            return 0

    old_snap = MarketSnapshot(
        generated_at=t_1500,
        last_external_sync_at=t_1500,
        real_prices={
            ticker: {
                "price": 5350.0,
                "previous_close": 5300.0,
                "source": "YAHOO_LIVE",
                "observed_at": t_1500.isoformat(),
            }
        },
        quotes={},
        session_open={},
        fx=(1500.0, 1450.0),
        fx_last_update_at=t_1500,
        last_real_update_at=t_1500,
    )
    fake_redis = _FakeRedis({SNAPSHOT_KEY: encode_snapshot(old_snap)})
    broker = InMemoryBroker()

    async def _override_task_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    async def _override_task_redis() -> AsyncGenerator[Any, None]:
        yield fake_redis

    broker.dependency_overrides[get_task_db_session] = _override_task_db
    broker.dependency_overrides[get_task_redis] = _override_task_redis
    task_fn = broker.register_task(persist_cached_market_prices.original_func)
    task_res = await (await task_fn.kiq()).wait_result()
    assert not task_res.is_err, task_res.error
    assert task_res.return_value == 0

    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.current_price == Decimal("5510.00000000")


async def test_criterion_9_manual_import_and_sync_metrics_reset_price_observed_at(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """
    Criterion 9:
    With GGAL=5500 at 15:05Z, loading 5000 via /holdings, /upload, /ingestion/upload-report,
    or calling POST /market/sync-metrics resets price_observed_at=NULL, and repeating 15:05Z
    restores 5500. Import without price preserves price_observed_at unless currency changes.
    """
    from app.models.asset import AssetModel
    from app.models.holding import HoldingModel
    from app.services.market_price_sync import MarketPriceSync, _as_utc

    _, trader_headers = await _create_trader(session_factory, prefix="c9t")

    # Create ADMIN user for POST /market/sync-metrics
    admin_uuid = uuid.uuid4()
    admin_email = f"c9a_{admin_uuid.hex[:8]}@investai.test"
    async with session_factory() as session:
        session.add(
            UserModel(
                id=admin_uuid,
                email=admin_email,
                hashed_password=get_password_hash("AdminPass!123", rounds=4),
                full_name="C9 Admin",
                is_active=True,
                role=UserRole.ADMIN,
                investor_profile="MODERATE",
            )
        )
        await session.commit()
    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_uuid, UserRole.ADMIN, email=admin_email)}"
    }

    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=trader_headers,
        json={
            "name": "C9 Reset Portfolio",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "4500",
                    "current_price": "4500",
                }
            ],
        },
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]
    hid = p_res.json()["holdings"][0]["id"]

    t_1505 = datetime(2026, 12, 26, 15, 5, 0, tzinfo=UTC)
    snap = {
        "GGAL": {
            "price": 5500.0,
            "previous_close": 5400.0,
            "source": "YAHOO_LIVE",
            "observed_at": t_1505.isoformat(),
        }
    }
    sync = MarketPriceSync(session_factory)
    assert await sync.persist(snap) == 1

    # 1. Manual POST /holdings sets 5000 -> price_observed_at=NULL; repeat snap restores 5500
    h_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=trader_headers,
        json={
            "ticker": "GGAL",
            "quantity": "10",
            "average_buy_price": "5000",
            "current_price": "5000",
            "expected_version": 1,
        },
    )
    assert h_res.status_code == 201
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.price_observed_at is None
    assert await sync.persist(snap) == 1
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.current_price == Decimal("5500.00000000")
        assert _as_utc(h.price_observed_at) == t_1505

    # 2. POST /upload sets 5000 -> price_observed_at=NULL; repeat snap restores 5500
    csv_price = b"ticker,quantity,average_buy_price,current_price\nGGAL,12,5000,5000\n"
    up_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/upload",
        headers=trader_headers,
        files={"file": ("h.csv", csv_price, "text/csv")},
    )
    assert up_res.status_code == 200
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.price_observed_at is None
    assert await sync.persist(snap) == 1
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.current_price == Decimal("5500.00000000")

    # 3. POST /ingestion/upload-report writes a non-market price (addition and currency change)
    #    -> price_observed_at=NULL; repeating 15:05Z snapshot restores 5500.00
    snap_with_ypfd = {
        **snap,
        "YPFD": {
            "price": 5500.0,
            "previous_close": 5400.0,
            "source": "YAHOO_LIVE",
            "observed_at": t_1505.isoformat(),
        },
    }
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker="YPFD",
                name="YPF",
                asset_type="EQUITY",
                currency="ARS",
                price_observed_at=t_1505,
                metrics_payload={"current_price": 5500.0},
            )
        )
        await session.commit()

    csv_ing_add = b"Ticker,Cantidad,PrecioCompra,Moneda\nYPFD,5,5000,ARS\n"
    ing_res = await async_client.post(
        "/api/v1/ingestion/upload-report",
        headers=trader_headers,
        data={"portfolio_id": pid, "mode": "MERGE"},
        files={"file": ("rep.csv", csv_ing_add, "text/csv")},
    )
    assert ing_res.status_code == 200
    async with session_factory() as session:
        h_ypfd = (
            await session.execute(
                sa.select(HoldingModel).where(
                    HoldingModel.portfolio_id == pid, HoldingModel.asset_ticker == "YPFD"
                )
            )
        ).scalar_one()
        assert h_ypfd.current_price == Decimal("5000.00000000")
        assert h_ypfd.price_observed_at is None
        ypfd_hid = h_ypfd.id
    assert await sync.persist(snap_with_ypfd) == 1
    async with session_factory() as session:
        h_ypfd = await session.get(HoldingModel, ypfd_hid)
        assert h_ypfd is not None
        assert h_ypfd.current_price == Decimal("5500.00000000")
        assert _as_utc(h_ypfd.price_observed_at) == t_1505

    # 3b. Import WITHOUT price preserves current_price and price_observed_at
    csv_no_price = b"Ticker,Cantidad\nGGAL,18\n"
    ing_nopx = await async_client.post(
        "/api/v1/ingestion/upload-report",
        headers=trader_headers,
        data={"portfolio_id": pid, "mode": "MERGE"},
        files={"file": ("nopx.csv", csv_no_price, "text/csv")},
    )
    assert ing_nopx.status_code == 200
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        assert h.current_price == Decimal("5500.00000000")
        assert _as_utc(h.price_observed_at) == t_1505

    # 3c. Currency change via /upload resets price_observed_at=NULL on both holding and asset
    custom_ticker = f"CC{uuid.uuid4().hex[:5].upper()}"
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker=custom_ticker,
                name=custom_ticker,
                asset_type="EQUITY",
                currency="ARS",
                price_observed_at=t_1505,
                metrics_payload={"current_price": 5500.0},
            )
        )
        await session.flush()
        h_cc = HoldingModel(
            portfolio_id=pid,
            asset_ticker=custom_ticker,
            quantity=Decimal("10"),
            average_buy_price=Decimal("5000"),
            current_price=Decimal("5500"),
            price_observed_at=t_1505,
        )
        session.add(h_cc)
        await session.commit()
        cc_hid = h_cc.id
    # Without both prices in the new currency, currency and stored prices are kept
    for row in (
        f"Ticker,Cantidad,Moneda\n{custom_ticker},11,USD\n",
        f"Ticker,Cantidad,Precio Actual,Moneda\n{custom_ticker},11,4,USD\n",
    ):
        kept_res = await async_client.post(
            f"/api/v1/portfolios/{pid}/upload",
            headers=trader_headers,
            files={"file": ("cc.csv", row.encode(), "text/csv")},
        )
        assert kept_res.status_code == 200
        assert any("se conservaron" in w for w in kept_res.json()["warnings"])
        async with session_factory() as session:
            h_kept = await session.get(HoldingModel, cc_hid)
            a_kept = await session.get(AssetModel, custom_ticker)
            assert h_kept is not None and a_kept is not None
            assert a_kept.currency == "ARS"
            assert h_kept.quantity == Decimal("11")
            assert h_kept.average_buy_price == Decimal("5000")
            assert h_kept.current_price == Decimal("5500")
            assert _as_utc(h_kept.price_observed_at) == t_1505

    csv_cc = f"Ticker,Cantidad,Precio Compra,Moneda\n{custom_ticker},12,4,USD\n".encode()
    cc_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/upload",
        headers=trader_headers,
        files={"file": ("cc.csv", csv_cc, "text/csv")},
    )
    assert cc_res.status_code == 200
    async with session_factory() as session:
        h_cc_after = await session.get(HoldingModel, cc_hid)
        a_cc_after = await session.get(AssetModel, custom_ticker)
        assert h_cc_after is not None and a_cc_after is not None
        assert a_cc_after.currency == "USD"
        assert h_cc_after.average_buy_price == Decimal("4")
        assert h_cc_after.current_price == Decimal("4")
        assert a_cc_after.price_observed_at is None
        assert h_cc_after.price_observed_at is None

    # 4. POST /market/sync-metrics resets assets.price_observed_at=NULL; repeat snap restores 5500
    sm_res = await async_client.post(
        "/api/v1/market/sync-metrics?live=false", headers=admin_headers
    )
    assert sm_res.status_code == 200
    async with session_factory() as session:
        a = await session.get(AssetModel, "GGAL")
        assert a is not None
        assert a.price_observed_at is None
    assert await sync.persist(snap) == 1
    async with session_factory() as session:
        a = await session.get(AssetModel, "GGAL")
        assert a is not None
        assert (a.metrics_payload or {})["current_price"] == 5500.0
        assert _as_utc(a.price_observed_at) == t_1505


async def test_criterion_10_settlement_with_older_quote_keeps_newer_holding_price(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Criterion 10:
    Holding with 5500.00 @ 15:05Z and order filled at 5490.00 with quote.observed_at=15:04Z ->
    cash settles at 5490.00, while holding keeps 5500.00 and 15:05Z.
    """
    from app.domain.services.order_settlement import settle_order
    from app.models.holding import HoldingModel
    from app.services.market_price_sync import _as_utc

    _, headers = await _create_trader(session_factory, prefix="c10")
    t_1505 = datetime(2026, 12, 22, 15, 5, 0, tzinfo=UTC)  # 12:05 ART (BYMA open)
    t_1504 = datetime(2026, 12, 22, 15, 4, 0, tzinfo=UTC)  # 12:04 ART (older by 60s, still fresh)

    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "C10 Portfolio",
            "cash_balance_ars": "200000.00",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "5000.00",
                    "current_price": "5500.00",
                }
            ],
        },
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]
    hid = p_res.json()["holdings"][0]["id"]

    # Stamp holding with 5500.00 @ 15:05Z
    async with session_factory() as session:
        h = await session.get(HoldingModel, hid)
        assert h is not None
        h.price_observed_at = t_1505
        await session.commit()

    # Quote is 5490.00 observed at 15:04Z (clock at 15:05Z -> 60s old -> LIVE/fresh & in-session)
    _seed_live_quote(monkeypatch, {"GGAL": 5490.0}, observed_at=t_1504)
    from app.domain.services.market_data_provider import PublicMarket10YProvider

    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: t_1505))

    ord_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 2,
        },
    )
    assert ord_res.status_code == 201
    exec_res = await async_client.post(
        f"/api/v1/orders/{ord_res.json()['id']}/execute", headers=headers
    )
    assert exec_res.status_code == 200

    expected_cash = settle_order(
        side="BUY",
        quantity=2,
        price=Decimal("5490.00"),
        cash=Decimal("200000.00"),
        held_quantity=Decimal("10"),
        held_average_price=Decimal("5000.00"),
    ).new_cash

    async with session_factory() as session:
        port = await session.get(PortfolioModel, pid)
        h = await session.get(HoldingModel, hid)
        assert port is not None and h is not None
        assert port.cash_balance_ars == expected_cash
        assert h.quantity == Decimal("12")
        assert h.current_price == Decimal("5500.00000000")
        assert _as_utc(h.price_observed_at) == t_1505


@pytest.mark.postgres_only
async def test_criterion_11_locked_portfolio_skipped_without_waiting_and_updated_after_release(
    test_engine: sa.ext.asyncio.AsyncEngine,
) -> None:
    """
    Criterion 11 (PG):
    With another transaction locking Portfolio A, MarketPriceSync updates Portfolio B without
    waiting. After Portfolio A is released, the same snapshot updates Portfolio A.
    """
    from app.models.asset import AssetModel
    from app.models.holding import HoldingModel
    from app.services.market_price_sync import MarketPriceSync, _as_utc

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker = f"SK{suffix.upper()}"
    user = UserModel(
        id=uuid.uuid4(),
        email=f"c11_{suffix}@investai.test",
        hashed_password="unused",
        full_name="C11 Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    p_a = PortfolioModel(id=str(uuid.uuid4()), user_id=str(user.id), name="Portfolio A")
    p_b = PortfolioModel(id=str(uuid.uuid4()), user_id=str(user.id), name="Portfolio B")
    asset = AssetModel(ticker=ticker, name=ticker, asset_type="EQUITY", currency="ARS")

    try:
        async with sessions.begin() as session:
            session.add_all([user, asset])
            await session.flush()
            session.add_all([p_a, p_b])
            await session.flush()
            h_a = HoldingModel(
                portfolio_id=p_a.id,
                asset_ticker=ticker,
                quantity=Decimal("10"),
                average_buy_price=Decimal("100"),
                current_price=Decimal("100"),
            )
            h_b = HoldingModel(
                portfolio_id=p_b.id,
                asset_ticker=ticker,
                quantity=Decimal("10"),
                average_buy_price=Decimal("100"),
                current_price=Decimal("100"),
            )
            session.add_all([h_a, h_b])
            await session.flush()
            hid_a, hid_b = h_a.id, h_b.id

        t_obs = datetime(2026, 12, 26, 15, 10, 0, tzinfo=UTC)
        snap = {
            ticker: {
                "price": 150.0,
                "previous_close": 100.0,
                "source": "YAHOO_LIVE",
                "observed_at": t_obs.isoformat(),
            }
        }
        sync = MarketPriceSync(sessions)

        # Hold FOR NO KEY UPDATE on Portfolio A while MarketPriceSync runs
        async with sessions() as blocker:
            await blocker.execute(
                sa.select(PortfolioModel)
                .where(PortfolioModel.id == p_a.id)
                .with_for_update(key_share=True)
            )
            # Must finish immediately without waiting on blocker
            async with asyncio.timeout(5):
                written_1 = await sync.persist(snap)
            assert written_1 == 1

            async with sessions() as check_s:
                row_a = await check_s.get(HoldingModel, hid_a)
                row_b = await check_s.get(HoldingModel, hid_b)
                assert row_a is not None and row_b is not None
                assert row_a.current_price == Decimal("100.00000000")
                assert row_b.current_price == Decimal("150.00000000")
                assert _as_utc(row_b.price_observed_at) == t_obs

            await blocker.rollback()

        # After releasing Portfolio A, the exact same snapshot updates Portfolio A
        written_2 = await sync.persist(snap)
        assert written_2 == 1
        async with sessions() as check_s:
            row_a = await check_s.get(HoldingModel, hid_a)
            assert row_a is not None
            assert row_a.current_price == Decimal("150.00000000")
            assert _as_utc(row_a.price_observed_at) == t_obs
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.id.in_([p_a.id, p_b.id]))
            )
            await session.execute(sa.delete(AssetModel).where(AssetModel.ticker == ticker))
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


@pytest.mark.postgres_only
async def test_pg_market_price_sync_vs_settlement_and_upload_no_deadlock_no_regression(
    test_engine: sa.ext.asyncio.AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    §4 PG concurrency:
    MarketPriceSync running concurrently against _settle_order_on_portfolio and against
    upload_portfolio_file on the same portfolio completes without deadlock or price_observed_at regression.
    """
    import io

    from app.api.v1.endpoints.imports import upload_portfolio_file
    from app.api.v1.endpoints.orders import execute_order
    from app.models.asset import AssetModel
    from app.models.holding import HoldingModel
    from app.models.rebalance_order import RebalanceOrderModel
    from app.services.market_price_sync import MarketPriceSync, _as_utc
    from fastapi import UploadFile

    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker = f"MS{suffix.upper()}"
    t_old = datetime(2026, 12, 22, 16, 59, 0, tzinfo=UTC)
    t_new = datetime(2026, 12, 22, 17, 0, 0, tzinfo=UTC)
    _seed_live_quote(monkeypatch, {ticker: 100.0}, observed_at=t_new)

    user = UserModel(
        id=uuid.uuid4(),
        email=f"ms_{suffix}@investai.test",
        hashed_password="unused",
        full_name="MS Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="MS Portfolio",
        cash_balance_ars=Decimal("100000"),
    )
    asset = AssetModel(ticker=ticker, name=ticker, asset_type="EQUITY", currency="ARS")
    order_id = str(uuid.uuid4())

    try:
        async with sessions.begin() as session:
            session.add_all([user, asset])
            await session.flush()
            session.add(portfolio)
            await session.flush()
            holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=ticker,
                quantity=Decimal("10"),
                average_buy_price=Decimal("95"),
                current_price=Decimal("95"),
                price_observed_at=t_old,
            )
            session.add(holding)
            session.add(
                RebalanceOrderModel(
                    id=order_id,
                    portfolio_id=portfolio.id,
                    ticker=ticker,
                    side="BUY",
                    currency="ARS",
                    current_weight=Decimal("0"),
                    target_weight=Decimal("0"),
                    delta_amount=Decimal("200"),
                    estimated_shares=2,
                    price_used=Decimal("100"),
                    status="PENDING",
                    justification="MS race test",
                )
            )
            await session.flush()
            hid = holding.id

        sync = MarketPriceSync(sessions)
        snap_newer = {
            ticker: {
                "price": 105.0,
                "previous_close": 100.0,
                "source": "YAHOO_LIVE",
                "observed_at": datetime(2026, 12, 22, 17, 1, 0, tzinfo=UTC).isoformat(),
            }
        }

        # 1. MarketPriceSync vs execute_order (settlement) concurrently
        async with asyncio.timeout(_RACE_TIMEOUT_SECONDS):
            res_exec, res_sync = await asyncio.gather(
                _run_committed_new_session(sessions, lambda db: execute_order(order_id, user, db)),
                sync.persist(snap_newer),
            )
        assert res_exec.status == "EXECUTED"
        assert isinstance(res_sync, int)

        async with sessions() as session:
            h = await session.get(HoldingModel, hid)
            assert h is not None
            assert h.quantity == Decimal("12")
            assert _as_utc(h.price_observed_at) is not None
            assert _as_utc(h.price_observed_at) >= t_new

        # 2. MarketPriceSync vs upload_portfolio_file concurrently
        csv_bytes = f"ticker,quantity,average_buy_price,current_price\n{ticker},15,98,99\n".encode()
        upload = UploadFile(io.BytesIO(csv_bytes), filename="ms.csv")
        snap_even_newer = {
            ticker: {
                "price": 108.0,
                "previous_close": 100.0,
                "source": "YAHOO_LIVE",
                "observed_at": datetime(2026, 12, 22, 17, 2, 0, tzinfo=UTC).isoformat(),
            }
        }
        async with asyncio.timeout(_RACE_TIMEOUT_SECONDS):
            res_up, res_sync2 = await asyncio.gather(
                _run_committed_new_session(
                    sessions, lambda db: upload_portfolio_file(portfolio.id, user, db, upload)
                ),
                sync.persist(snap_even_newer),
            )
        assert res_up.valid_records_count == 1
        assert isinstance(res_sync2, int)

        # Regardless of interleaving order, re-running snap_even_newer converges to 108 @ 17:02Z
        await sync.persist(snap_even_newer)
        async with sessions() as session:
            h = await session.get(HoldingModel, hid)
            assert h is not None
            assert h.quantity == Decimal("15")
            assert h.current_price == Decimal("108.00000000")
            assert _as_utc(h.price_observed_at) == datetime(2026, 12, 22, 17, 2, 0, tzinfo=UTC)
    finally:
        async with sessions.begin() as session:
            await session.execute(
                sa.delete(PortfolioModel).where(PortfolioModel.id == portfolio.id)
            )
            await session.execute(sa.delete(AssetModel).where(AssetModel.ticker == ticker))
            await session.execute(sa.delete(UserModel).where(UserModel.id == user.id))


async def _run_committed_new_session(sessions: async_sessionmaker[AsyncSession], op: Any) -> Any:
    async with sessions() as session:
        return await _run_committed(session, op)
