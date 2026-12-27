"""
Hardening tests for migration 002_monetary_numeric_20_8 (L-01, database-reviewer findings).

Covers: table lock before the pre-flight, offline ``--sql`` output, exhaustive pre-flight
reporting, silent-rounding-to-zero detection and ``lock_timeout`` not leaking past the migration.
"""

from __future__ import annotations

import asyncio
import io
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine.url import make_url

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
_REV_001 = "001_initial_schema"
_REV_002 = "002_monetary_numeric_20_8"


def _offline_sql() -> str:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option(
        "sqlalchemy.url", "postgresql+asyncpg://u:p@offline.invalid:5432/offline_db"
    )
    buffer = io.StringIO()
    cfg.output_buffer = buffer
    command.upgrade(cfg, f"{_REV_001}:{_REV_002}", sql=True)
    return buffer.getvalue()


@pytest.mark.integration
class TestOffline002Script:
    """``alembic upgrade 001:002 --sql`` must be self-sufficient SQL."""

    def test_offline_script_locks_checks_backfills_and_restores_lock_timeout(self) -> None:
        sql = _offline_sql()

        lock_at = sql.index("LOCK TABLE")
        preflight_at = sql.index("DO $$")
        first_alter_at = sql.index("ALTER TABLE")
        backfill_at = sql.index("UPDATE rebalance_orders")
        restore_at = sql.rindex("lock_timeout")

        assert "SHARE ROW EXCLUSIVE" in sql
        assert lock_at < preflight_at < first_alter_at < backfill_at
        assert restore_at > backfill_at, "lock_timeout must be restored after the last statement"
        assert "'AL30D'" in sql and "SET currency = 'USD'" in sql

    def test_offline_preflight_raises_on_every_rule(self) -> None:
        sql = _offline_sql()
        block = sql[sql.index("DO $$") : sql.index("$$;", sql.index("DO $$")) + 3]

        assert "RAISE EXCEPTION" in block
        for table, column in (
            ("portfolios", "cash_balance_ars"),
            ("holdings", "quantity"),
            ("rebalance_orders", "price_used"),
            ("assets", "cedear_ratio"),
        ):
            assert f"{table}.{column}" in block


def _pg_urls() -> tuple[str, str, str, str]:
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    parsed = make_url(raw_url)
    temp_db = f"investai_l01_hard_{uuid.uuid4().hex[:8]}_test"
    base = f"{parsed.username}:{parsed.password}@{parsed.host}:{parsed.port or 5432}"
    return (
        f"postgresql://{base}/postgres",
        f"postgresql://{base}/{temp_db}",
        f"postgresql+asyncpg://{base}/{temp_db}",
        temp_db,
    )


@contextmanager
def _temp_db_at_001() -> Iterator[tuple[Config, str, str]]:
    """Disposable PostgreSQL database upgraded to 001 and seeded with one valid portfolio."""
    admin_dsn, target_dsn, async_url, temp_db = _pg_urls()

    async def _admin(sql: str) -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(_admin(f'CREATE DATABASE "{temp_db}"'))
    try:
        cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))
        command.upgrade(cfg, _REV_001)

        user_id, port_id = str(uuid.uuid4()), str(uuid.uuid4())
        now = datetime.now(UTC)

        async def _seed(conn: asyncpg.Connection) -> None:
            await conn.execute(
                "INSERT INTO users (id, email, hashed_password, full_name, is_active, role,"
                " created_at, updated_at, investor_profile)"
                " VALUES ($1, 'hard@investai.com', 'h', 'Hard', true, 'TRADER', $2, $2, 'MODERATE')",
                user_id,
                now,
            )
            await conn.execute(
                "INSERT INTO assets (ticker, name, asset_type, currency, sector, market)"
                " VALUES ('GGAL', 'Galicia', 'EQUITY', 'ARS', 'FINANCIALS', 'BYMA')"
            )
            await conn.execute(
                "INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars,"
                " cash_balance_usd, updated_at) VALUES ($1, $2, 'P', 'MODERATE', 10.0, 10.0, $3)",
                port_id,
                user_id,
                now,
            )
            await conn.execute(
                "INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price,"
                " current_price) VALUES ($1, 'GGAL', 5.0, 100.0, 110.0)",
                port_id,
            )

        async def _run(fn: Any) -> Any:
            conn = await asyncpg.connect(target_dsn)
            try:
                return await fn(conn)
            finally:
                await conn.close()

        asyncio.run(_run(_seed))
        yield cfg, port_id, target_dsn
    finally:

        async def _drop() -> None:
            conn = await asyncpg.connect(admin_dsn)
            try:
                await conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = $1 AND pid <> pg_backend_pid()",
                    temp_db,
                )
                await conn.execute(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)')
            finally:
                await conn.close()

        asyncio.run(_drop())


def _exec(dsn: str, sql: str) -> None:
    async def _go() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(_go())


@pytest.mark.integration
@pytest.mark.postgres_only
class TestPreflightAndLocking:
    def test_preflight_reports_every_invalid_row_not_just_the_first(self) -> None:
        with _temp_db_at_001() as (cfg, port_id, dsn):
            _exec(dsn, f"UPDATE portfolios SET cash_balance_ars = -1 WHERE id = '{port_id}'")
            _exec(dsn, "UPDATE holdings SET quantity = 'Infinity'::double precision")

            with pytest.raises(RuntimeError) as exc:
                command.upgrade(cfg, _REV_002)

            message = str(exc.value)
            assert "portfolios.cash_balance_ars" in message
            assert "holdings.quantity" in message
            assert port_id in message

    def test_preflight_aborts_when_a_nonzero_value_would_round_to_zero(self) -> None:
        with _temp_db_at_001() as (cfg, _port_id, dsn):
            _exec(dsn, "UPDATE holdings SET quantity = 1e-10")

            with pytest.raises(RuntimeError) as exc:
                command.upgrade(cfg, _REV_002)

            assert "holdings.quantity" in str(exc.value)
            assert "round" in str(exc.value).lower()

    def test_tables_are_write_locked_before_the_first_preflight_query(self) -> None:
        """Closes the window between pre-flight and ALTER: lock first, then validate."""
        with _temp_db_at_001() as (cfg, _port_id, dsn):
            sync_url = dsn.replace("postgresql://", "postgresql+psycopg2://", 1)
            engine = sa.create_engine(sync_url)
            locked: dict[str, list[str]] = {}

            @sa.event.listens_for(engine, "before_cursor_execute")
            def _capture(conn: Any, cursor: Any, statement: str, *_a: Any) -> None:
                is_preflight = statement.lstrip().upper().startswith("SELECT") and (
                    "FROM portfolios" in statement or "FROM holdings" in statement
                )
                if is_preflight and "preflight" not in locked:
                    probe = conn.connection.cursor()
                    probe.execute(
                        "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                        " WHERE l.pid = pg_backend_pid() AND l.mode = 'ShareRowExclusiveLock'"
                        " ORDER BY c.relname"
                    )
                    locked["preflight"] = [row[0] for row in probe.fetchall()]
                    probe.close()

            try:
                with engine.connect() as connection:
                    cfg.attributes["connection"] = connection
                    command.upgrade(cfg, _REV_002)
            finally:
                engine.dispose()

            assert locked["preflight"] == [
                "assets",
                "holdings",
                "portfolios",
                "rebalance_orders",
            ]

    def test_concurrent_writer_blocks_the_migration_instead_of_slipping_in(self) -> None:
        """An open write transaction must stop the migration at the table lock (lock timeout)."""
        with _temp_db_at_001() as (cfg, port_id, dsn):

            async def _scenario() -> BaseException | None:
                writer = await asyncpg.connect(dsn)
                tx = writer.transaction()
                await tx.start()
                try:
                    await writer.execute(
                        f"UPDATE portfolios SET cash_balance_ars = 99 WHERE id = '{port_id}'"
                    )
                    try:
                        await asyncio.to_thread(command.upgrade, cfg, _REV_002)
                    except BaseException as exc:  # noqa: BLE001 - asserted by the caller
                        return exc
                    return None
                finally:
                    await tx.rollback()
                    await writer.close()

            failure = asyncio.run(_scenario())
            assert failure is not None, "migration must not proceed past an in-flight writer"
            assert "lock timeout" in str(failure).lower()

    def test_lock_timeout_is_restored_before_the_version_is_stamped(self) -> None:
        """The whole run is one transaction: SET LOCAL must not reach later migrations."""
        with _temp_db_at_001() as (cfg, _port_id, dsn):
            sync_url = dsn.replace("postgresql://", "postgresql+psycopg2://", 1)
            engine = sa.create_engine(sync_url)
            seen: dict[str, str] = {}

            @sa.event.listens_for(engine, "before_cursor_execute")
            def _capture(conn: Any, cursor: Any, statement: str, *_a: Any) -> None:
                if statement.lstrip().upper().startswith("UPDATE ALEMBIC_VERSION"):
                    probe = conn.connection.cursor()
                    probe.execute("SHOW lock_timeout")
                    seen["lock_timeout"] = probe.fetchone()[0]
                    probe.close()

            try:
                with engine.connect() as connection:
                    cfg.attributes["connection"] = connection
                    command.upgrade(cfg, _REV_002)
            finally:
                engine.dispose()

            assert seen["lock_timeout"] == "0", f"leaked lock_timeout={seen.get('lock_timeout')}"


def _fetch(dsn: str, sql: str) -> list[Any]:
    async def _go() -> list[Any]:
        conn = await asyncpg.connect(dsn)
        try:
            return list(await conn.fetch(sql))
        finally:
            await conn.close()

    return asyncio.run(_go())


def _seed_orders(dsn: str, port_id: str) -> None:
    _exec(
        dsn,
        "INSERT INTO assets (ticker, name, asset_type, currency, sector, market)"
        " VALUES ('AL30D', 'AL30D', 'BOND', 'USD', 'SOVEREIGN', 'BYMA');"
        " INSERT INTO rebalance_orders (id, portfolio_id, ticker, side, current_weight,"
        " target_weight, delta_amount, estimated_shares, price_used, status, justification,"
        f" created_at) VALUES ('{uuid.uuid4()}', '{port_id}', 'GGAL', 'BUY', 1, 2, 3, 1, 4,"
        f" 'PENDING', 'j', now()), ('{uuid.uuid4()}', '{port_id}', 'AL30D', 'BUY', 1, 2, 3, 1, 4,"
        " 'PENDING', 'j', now())",
    )


@pytest.mark.integration
@pytest.mark.postgres_only
class TestOfflineScriptExecutesOnPostgres:
    """The generated ``--sql`` script is only worth shipping if it really runs."""

    def test_script_converts_columns_backfills_currency_and_stamps_version(self) -> None:
        script = _offline_sql()
        with _temp_db_at_001() as (_cfg, port_id, dsn):
            _seed_orders(dsn, port_id)

            _exec(dsn, script)

            types = _fetch(
                dsn,
                "SELECT data_type FROM information_schema.columns"
                " WHERE table_name = 'holdings' AND column_name = 'quantity'",
            )
            currencies = {
                r["ticker"]: r["currency"]
                for r in _fetch(dsn, "SELECT ticker, currency FROM rebalance_orders")
            }
            version = _fetch(dsn, "SELECT version_num FROM alembic_version")

            assert types[0]["data_type"] == "numeric"
            assert currencies == {"GGAL": "ARS", "AL30D": "USD"}
            assert version[0]["version_num"] == _REV_002

    def test_script_aborts_on_invalid_data_and_leaves_schema_untouched(self) -> None:
        script = _offline_sql()
        with _temp_db_at_001() as (_cfg, port_id, dsn):
            _exec(dsn, f"UPDATE portfolios SET cash_balance_ars = -5 WHERE id = '{port_id}'")

            with pytest.raises(asyncpg.PostgresError) as exc:
                _exec(dsn, script)

            assert "Preflight abort" in str(exc.value)
            assert "portfolios.cash_balance_ars" in str(exc.value)
            types = _fetch(
                dsn,
                "SELECT data_type FROM information_schema.columns"
                " WHERE table_name = 'holdings' AND column_name = 'quantity'",
            )
            assert types[0]["data_type"] == "double precision"
