"""
Integration tests for migration 008_timescaledb_bars_assets (L-09, T-2.1.4).

Covers Criteria 1, 2, 3, 6 and 8 of docs/designs/L-09/01-series-de-tiempo.md across
SQLite, PostgreSQL with TimescaleDB, and PostgreSQL without TimescaleDB / without privilege.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.api.v1.endpoints.market import _upsert_asset_metrics_in_db
from app.core import database
from app.core.config import settings
from app.domain.services.portfolio_reconciliation import PortfolioReconciliationPlanner
from app.services.portfolio_service import ensure_asset
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.integration

_BACKEND_DIR = Path(__file__).resolve().parents[2]
REV_001 = "001_initial_schema"
REV_007 = "007_idempotency_version_obs_at"
REV_008 = "008_timescaledb_bars_assets"


def _sqlite_cfg(db_path: Path) -> Config:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    cfg.attributes["configure_logger"] = False
    return cfg


def _admin_dsn(raw_url: str) -> str:
    parsed = make_url(raw_url)
    return (
        f"postgresql://{parsed.username}:{parsed.password}"
        f"@{parsed.host}:{parsed.port or 5432}/postgres"
    )


def _db_urls(
    raw_url: str, db_name: str, *, username: str | None = None, password: str | None = None
) -> tuple[str, str]:
    parsed = make_url(raw_url)
    user = username or parsed.username
    pwd = password or parsed.password
    async_url = f"postgresql+asyncpg://{user}:{pwd}@{parsed.host}:{parsed.port or 5432}/{db_name}"
    dsn = f"postgresql://{user}:{pwd}@{parsed.host}:{parsed.port or 5432}/{db_name}"
    return async_url, dsn


@contextmanager
def _temp_pg_db(
    prefix: str, *, template: str | None = None
) -> Generator[tuple[Config, str, str], None, None]:
    assert TEST_DATABASE_URL is not None
    admin_dsn = _admin_dsn(TEST_DATABASE_URL)
    db_name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    async_url, target_dsn = _db_urls(TEST_DATABASE_URL, db_name)
    tpl_clause = f' TEMPLATE "{template}"' if template else ""

    async def _create() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'CREATE DATABASE "{db_name}"{tpl_clause}')
        finally:
            await conn.close()

    async def _drop() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        finally:
            await conn.close()

    asyncio.run(_create())
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    try:
        yield cfg, async_url, target_dsn
    finally:
        asyncio.run(_drop())


async def _pg_fetch(dsn: str, query: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


async def _pg_fetchval(dsn: str, query: str, *args: Any) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(query, *args)
    finally:
        await conn.close()


async def _pg_exec(dsn: str, query: str, *args: Any) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(query, *args)
    finally:
        await conn.close()


def _seed_pre_008_assets_and_bars(conn: sa.Connection) -> None:
    """Insert representative assets and 3 market_bars rows on revision 007."""
    is_pg = conn.dialect.name == "postgresql"

    def _num(v: Decimal | None) -> Decimal | str | None:
        if v is None:
            return None
        return v if is_pg else str(v)

    bars = [
        (
            str(uuid.uuid4()),
            "GGAL",
            "1d",
            datetime(2026, 12, 22, 13, 30, tzinfo=UTC),
            Decimal("5000.1234"),
            Decimal("5100.5678"),
            Decimal("4950.0000"),
            Decimal("5050.2500"),
            Decimal("120000.0000"),
            Decimal("5025.0000"),
        ),
        (
            str(uuid.uuid4()),
            "AAPL",
            "1d",
            datetime(2026, 12, 23, 13, 30, tzinfo=UTC),
            Decimal("30000.0000"),
            Decimal("30500.0000"),
            Decimal("29900.0000"),
            Decimal("30320.0000"),
            Decimal("520000.0000"),
            Decimal("30200.0000"),
        ),
        (
            str(uuid.uuid4()),
            "SPY",
            "5m",
            datetime(2026, 12, 24, 14, 0, tzinfo=UTC),
            Decimal("21600.0000"),
            Decimal("21700.0000"),
            Decimal("21550.0000"),
            Decimal("21680.0000"),
            Decimal("41000.0000"),
            Decimal("21640.0000"),
        ),
    ]
    for b in bars:
        conn.execute(
            sa.text(
                "INSERT INTO market_bars "
                "(id, ticker, timeframe, timestamp, open_price, high_price, low_price, close_price, volume, vwap) "
                "VALUES (:id, :t, :tf, :ts, :o, :h, :l, :c, :v, :vw)"
            ),
            {
                "id": b[0],
                "t": b[1],
                "tf": b[2],
                "ts": b[3] if is_pg else b[3].isoformat(),
                "o": _num(b[4]),
                "h": _num(b[5]),
                "l": _num(b[6]),
                "c": _num(b[7]),
                "v": _num(b[8]),
                "vw": _num(b[9]),
            },
        )

    assets = [
        ("AL30", "Bono AL30", "BOND_SOVEREIGN", "ARS", "GOVERNMENT", "BYMA", 100, None, None),
        ("AAPL", "Apple CEDEAR", "CEDEAR", "ARS", "TECHNOLOGY", "BYMA", 1, Decimal("10"), None),
        ("SPY", "SPY CEDEAR", "CEDEAR", "ARS", "INDEX_ETF", "BYMA", 1, Decimal("20"), "SPY"),
        ("MELI", "MELI CEDEAR", "CEDEAR", "ARS", "TECHNOLOGY", "BYMA", 1, Decimal("60"), "MELI"),
        ("GGAL", "Galicia", "EQUITY", "ARS", "FINANCIAL_SERVICES", "BYMA", 1, Decimal("10"), None),
        ("META", "Meta CEDEAR", "CEDEAR", "ARS", "TECHNOLOGY", "BYMA", 1, Decimal("20"), "META"),
        ("NVDA_US", "NVDA Direct", "EQUITY", "USD", "TECHNOLOGY", "NASDAQ", 1, None, None),
    ]
    for a in assets:
        conn.execute(
            sa.text(
                "INSERT INTO assets "
                "(ticker, name, asset_type, currency, sector, market, price_unit, cedear_ratio, underlying_ticker) "
                "VALUES (:t, :n, :at, :cur, :sec, :mkt, :pu, :cr, :ut)"
            ),
            {
                "t": a[0],
                "n": a[1],
                "at": a[2],
                "cur": a[3],
                "sec": a[4],
                "mkt": a[5],
                "pu": a[6],
                "cr": _num(a[7]),
                "ut": a[8],
            },
        )


# ---------------------------------------------------------------------------
# Criterion 1: PG + TimescaleDB hypertable, 7d chunks, 30d compression, check
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
def test_migration_008_creates_hypertable_compression_and_passes_alembic_check() -> None:
    with _temp_pg_db("investai_l09_tsdb") as (cfg, _async_url, dsn):
        has_ts = asyncio.run(
            _pg_fetchval(
                dsn,
                "SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'",
            )
        )
        if not has_ts:
            if os.environ.get("CI"):
                pytest.fail("TimescaleDB extension must be available in CI")
            pytest.skip("TimescaleDB is not available on this PostgreSQL server")

        command.upgrade(cfg, "head")
        command.check(cfg)

        hypertables = asyncio.run(
            _pg_fetch(
                dsn,
                "SELECT hypertable_name, compression_enabled "
                "FROM timescaledb_information.hypertables WHERE hypertable_name = 'market_bars'",
            )
        )
        assert len(hypertables) == 1
        assert hypertables[0]["compression_enabled"] is True

        dims = asyncio.run(
            _pg_fetch(
                dsn,
                "SELECT column_name, time_interval "
                "FROM timescaledb_information.dimensions WHERE hypertable_name = 'market_bars'",
            )
        )
        assert len(dims) == 1
        assert dims[0]["column_name"] == "timestamp"
        assert dims[0]["time_interval"] == timedelta(days=7)

        jobs = asyncio.run(
            _pg_fetch(
                dsn,
                "SELECT proc_name, config "
                "FROM timescaledb_information.jobs "
                "WHERE hypertable_name = 'market_bars' AND proc_name = 'policy_compression'",
            )
        )
        assert len(jobs) == 1
        assert "30 days" in str(jobs[0]["config"])


# ---------------------------------------------------------------------------
# Criterion 2: Degradation without privilege (template0) or without extension
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
def test_migration_008_degrades_gracefully_without_extension_privilege(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert TEST_DATABASE_URL is not None
    admin_dsn = _admin_dsn(TEST_DATABASE_URL)
    role_name = f"l09_nopriv_{uuid.uuid4().hex[:8]}"
    role_pwd = "l09_nopriv_pwd"

    async def _create_role() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f"CREATE ROLE \"{role_name}\" LOGIN PASSWORD '{role_pwd}'")
        finally:
            await conn.close()

    async def _drop_role() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        finally:
            await conn.close()

    asyncio.run(_create_role())
    try:
        with _temp_pg_db("investai_l09_nopriv", template="template0") as (admin_cfg, _, dsn):
            command.upgrade(admin_cfg, REV_007)

            async def _grant_non_create() -> None:
                conn = await asyncpg.connect(dsn)
                try:
                    await conn.execute(
                        f'REVOKE CREATE ON DATABASE "{make_url(dsn).database}" FROM PUBLIC'
                    )
                    await conn.execute(
                        f'GRANT CONNECT, TEMP ON DATABASE "{make_url(dsn).database}" TO "{role_name}"'
                    )
                    await conn.execute(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role_name}"')
                    for tbl in ("market_bars", "assets", "alembic_version"):
                        await conn.execute(f'ALTER TABLE public."{tbl}" OWNER TO "{role_name}"')
                finally:
                    await conn.close()

            asyncio.run(_grant_non_create())
            user_async_url, _ = _db_urls(
                TEST_DATABASE_URL,
                make_url(dsn).database or "",
                username=role_name,
                password=role_pwd,
            )
            user_cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            user_cfg.set_main_option("sqlalchemy.url", user_async_url.replace("%", "%%"))
            user_cfg.attributes["configure_logger"] = False

            with caplog.at_level(logging.WARNING, logger="alembic.migration.008"):
                command.upgrade(user_cfg, REV_008)

            warnings_008 = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warnings_008) == 1

            cols = asyncio.run(
                _pg_fetch(
                    dsn,
                    "SELECT column_name, data_type, numeric_precision, numeric_scale "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'market_bars'",
                )
            )
            col_map = {r["column_name"]: r for r in cols}
            assert "id" not in col_map
            assert "session_type" in col_map
            for price_col in ("open_price", "high_price", "low_price", "close_price", "vwap"):
                assert (
                    col_map[price_col]["numeric_precision"],
                    col_map[price_col]["numeric_scale"],
                ) == (20, 8)

            indexes = asyncio.run(
                _pg_fetch(
                    dsn,
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'market_bars'",
                )
            )
            idx_names = {r["indexname"] for r in indexes}
            assert "pk_market_bars" in idx_names
            assert "ix_market_bars_ticker_timestamp" in idx_names
    finally:
        asyncio.run(_drop_role())


# ---------------------------------------------------------------------------
# Criteria 3 & 6: 007 -> 008 -> 007 -> 008 cycle + assets backfill (SQLite & PG)
# ---------------------------------------------------------------------------


def test_migration_008_roundtrip_and_assets_backfill_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "m008_cycle.db"
    cfg = _sqlite_cfg(db_path)
    command.upgrade(cfg, REV_007)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            _seed_pre_008_assets_and_bars(conn)

        command.upgrade(cfg, REV_008)

        with engine.begin() as conn:
            # Criterion 6: assets backfill
            rows = {
                r[0]: (r[1], Decimal(str(r[2])) if r[2] is not None else None, r[3])
                for r in conn.execute(
                    sa.text(
                        "SELECT ticker, market_calendar, cedear_ratio, underlying_ticker FROM assets"
                    )
                ).fetchall()
            }
            assert rows["AL30"] == ("BYMA_FIXED_INCOME", None, None)
            assert rows["AAPL"] == ("BYMA_EQUITY", Decimal("20"), "AAPL")
            assert rows["SPY"] == ("BYMA_EQUITY", Decimal("60"), "SPY")
            assert rows["MELI"] == ("BYMA_EQUITY", Decimal("120"), "MELI")
            assert rows["GGAL"] == ("BYMA_EQUITY", None, None)
            assert rows["META"] == ("BYMA_EQUITY", None, "META")
            assert rows["NVDA_US"] == ("US_EQUITIES_23X5", None, None)

            # Update 1 bar to 8 decimals before downgrade
            conn.execute(
                sa.text("UPDATE market_bars SET open_price = 5000.12345678 WHERE ticker = 'GGAL'")
            )

        # Downgrade 008 -> 007 and re-upgrade 007 -> 008
        command.downgrade(cfg, REV_007)
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT COUNT(*) FROM market_bars")).scalar_one() == 3
            val_007 = conn.execute(
                sa.text("SELECT open_price FROM market_bars WHERE ticker = 'GGAL'")
            ).scalar_one()
            assert Decimal(str(val_007)).quantize(Decimal("0.0001")) == Decimal("5000.1235")

        command.upgrade(cfg, REV_008)
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT COUNT(*) FROM market_bars")).scalar_one() == 3
    finally:
        engine.dispose()


@pytest.mark.postgres_only
def test_migration_008_roundtrip_and_assets_backfill_postgres() -> None:
    with _temp_pg_db("investai_l09_rt") as (cfg, _async_url, dsn):
        command.upgrade(cfg, REV_007)
        sync_url = dsn.replace("postgresql://", "postgresql+psycopg2://", 1)
        engine = sa.create_engine(sync_url)
        try:
            with engine.begin() as conn:
                _seed_pre_008_assets_and_bars(conn)

            command.upgrade(cfg, REV_008)

            with engine.begin() as conn:
                rows = {
                    r[0]: (r[1], r[2], r[3])
                    for r in conn.execute(
                        sa.text(
                            "SELECT ticker, market_calendar, cedear_ratio, underlying_ticker FROM assets"
                        )
                    ).fetchall()
                }
                assert rows["AL30"] == ("BYMA_FIXED_INCOME", None, None)
                assert rows["AAPL"] == ("BYMA_EQUITY", Decimal("20.00000000"), "AAPL")
                assert rows["SPY"] == ("BYMA_EQUITY", Decimal("60.00000000"), "SPY")
                assert rows["MELI"] == ("BYMA_EQUITY", Decimal("120.00000000"), "MELI")
                assert rows["GGAL"] == ("BYMA_EQUITY", None, None)
                assert rows["META"] == ("BYMA_EQUITY", None, "META")
                assert rows["NVDA_US"] == ("US_EQUITIES_23X5", None, None)

                conn.execute(
                    sa.text(
                        "UPDATE market_bars SET open_price = 5000.12345678 WHERE ticker = 'GGAL'"
                    )
                )
                exact_8 = conn.execute(
                    sa.text("SELECT open_price FROM market_bars WHERE ticker = 'GGAL'")
                ).scalar_one()
                assert exact_8 == Decimal("5000.12345678")

            # Downgrade immediately after upgrade (no deadlock with compression worker)
            command.downgrade(cfg, REV_007)
            with engine.connect() as conn:
                assert conn.execute(sa.text("SELECT COUNT(*) FROM market_bars")).scalar_one() == 3
                rounded_4 = conn.execute(
                    sa.text("SELECT open_price FROM market_bars WHERE ticker = 'GGAL'")
                ).scalar_one()
                assert rounded_4 == Decimal("5000.1235")

            command.upgrade(cfg, REV_008)
            with engine.connect() as conn:
                assert conn.execute(sa.text("SELECT COUNT(*) FROM market_bars")).scalar_one() == 3
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Criterion 6 (post-008 asset creation): bond gets BYMA_FIXED_INCOME
# ---------------------------------------------------------------------------


async def test_new_bond_assets_receive_byma_fixed_income_calendar(
    db_session: AsyncSession,
) -> None:
    asset_ensured = await ensure_asset(db_session, "GD38", asset_type="BOND_SOVEREIGN")
    assert asset_ensured.market_calendar == "BYMA_FIXED_INCOME"

    meta = {
        "ticker": "AL41",
        "name": "Bono AL41",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "ARS",
        "sector": "GOVERNMENT",
    }
    asset_metrics = await _upsert_asset_metrics_in_db(db_session, meta)
    assert asset_metrics.market_calendar == "BYMA_FIXED_INCOME"

    planner = PortfolioReconciliationPlanner()
    attrs = planner.build_asset_attributes(
        "AE38",
        "ARS",
        {"name": "Bono AE38", "asset_type": "BOND_SOVEREIGN", "sector": "GOVERNMENT"},
    )
    assert attrs["market_calendar"] == "BYMA_FIXED_INCOME"


# ---------------------------------------------------------------------------
# Criterion 8: Legacy 001 database without alembic_version is adopted to 008
# ---------------------------------------------------------------------------


async def test_legacy_001_database_without_alembic_version_is_adopted_to_008(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "legacy_001.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = _sqlite_cfg(db_file)
    command.upgrade(cfg, REV_001)
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE alembic_version")
        conn.commit()

    engine = create_async_engine(url)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.setattr(database, "_db_initialized", False)
    try:
        await database.init_db()
    finally:
        await engine.dispose()

    with sqlite3.connect(db_file) as conn:
        ver = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        mb_cols = {r[1] for r in conn.execute("PRAGMA table_info(market_bars)").fetchall()}
        asset_cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)").fetchall()}
    assert ver == [(REV_008,)]
    assert "id" not in mb_cols
    assert "session_type" in mb_cols
    assert "market_calendar" in asset_cols
