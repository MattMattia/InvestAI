"""
Integration tests for Alembic migration lifecycle, referential integrity (CASCADE / RESTRICT),
compound unique constraints, transactional rollback atomicity, and schema roundtrip
(Module 8.1 - Phase 3: `backend/tests/integration/test_alembic_lifecycle.py`).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from app.core import database
from app.core.config import settings
from app.core.database import BASELINE_REVISION, Base
from app.models import (
    AssetModel,
    HoldingModel,
    PortfolioModel,
    RiskAuditSnapshotModel,
    UserModel,
)
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, SAWarning
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
_DOMAIN_TABLES = {
    "users",
    "organizations",
    "org_memberships",
    "assets",
    "portfolios",
    "market_bars",
    "holdings",
    "rebalance_orders",
    "risk_audit_snapshots",
    "cash_movements",
    "idempotency_records",
}


@pytest.mark.integration
class TestAlembicLifecycleIntegration(unittest.TestCase):
    """Integration test suite certifying Alembic DDL lifecycle and relational integrity."""

    def test_alembic_lifecycle_upgrade_head_applies_and_stamps_version(self) -> None:
        """
        Execute command.upgrade(head) against an isolated database and verify that
        the version stored in alembic_version matches ScriptDirectory head and
        MigrationContext.get_current_revision().
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_upgrade.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            script_dir = ScriptDirectory.from_config(cfg)
            expected_head = script_dir.get_current_head()
            self.assertIsNotNone(expected_head)

            command.upgrade(cfg, "head")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    # 1. Verify version via MigrationContext
                    mc = MigrationContext.configure(conn)
                    current_rev = mc.get_current_revision()
                    self.assertEqual(current_rev, expected_head)

                    # 2. Verify version directly via SQL query
                    db_version = conn.execute(
                        sa.text("SELECT version_num FROM alembic_version")
                    ).scalar_one_or_none()
                    self.assertEqual(db_version, expected_head)

                    # 3. Verify all 7 domain tables exist
                    inspector = sa.inspect(conn)
                    existing_tables = set(inspector.get_table_names())
                    self.assertTrue(_DOMAIN_TABLES.issubset(existing_tables))
            finally:
                engine.dispose()

    def test_alembic_lifecycle_downgrade_base_removes_all_domain_tables_and_clears_version(
        self,
    ) -> None:
        """
        Execute command.upgrade(head) followed by command.downgrade(base) and verify
        that all 7 domain tables are dropped and alembic_version is cleared.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_downgrade.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            command.upgrade(cfg, "head")
            command.downgrade(cfg, "base")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    inspector = sa.inspect(conn)
                    remaining_tables = set(inspector.get_table_names())

                    # Verify no domain tables remain
                    self.assertEqual(
                        _DOMAIN_TABLES & remaining_tables,
                        set(),
                        "Domain tables were not fully dropped during downgrade",
                    )

                    # Verify alembic_version has no active revision
                    mc = MigrationContext.configure(conn)
                    self.assertIsNone(mc.get_current_revision())

                    version_count = conn.execute(
                        sa.text("SELECT COUNT(*) FROM alembic_version")
                    ).scalar()
                    self.assertEqual(version_count, 0)
            finally:
                engine.dispose()

    def test_alembic_lifecycle_full_roundtrip_upgrade_downgrade_upgrade_idempotency(
        self,
    ) -> None:
        """
        Execute full roundtrip upgrade('head') -> downgrade('base') -> upgrade('head')
        followed by an idempotent second upgrade('head') call, verifying index preservation
        and zero duplicate schema collision errors.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_roundtrip.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            # Roundtrip 1: upgrade -> downgrade -> upgrade
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "base")
            command.upgrade(cfg, "head")

            # Roundtrip 2: Idempotent no-op execution on already migrated head
            command.upgrade(cfg, "head")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    inspector = sa.inspect(conn)
                    current_tables = set(inspector.get_table_names())
                    self.assertTrue(_DOMAIN_TABLES.issubset(current_tables))

                    # Verify key indexes survived clean recreation
                    user_indexes = {ix["name"] for ix in inspector.get_indexes("users")}
                    self.assertIn("ix_users_email", user_indexes)

                    port_indexes = {ix["name"] for ix in inspector.get_indexes("portfolios")}
                    self.assertIn("ix_portfolios_user_id", port_indexes)

                    holding_indexes = {ix["name"] for ix in inspector.get_indexes("holdings")}
                    self.assertIn("ix_holdings_portfolio_id", holding_indexes)
                    self.assertIn("ix_holdings_asset_ticker", holding_indexes)

                    mb_indexes = {ix["name"] for ix in inspector.get_indexes("market_bars")}
                    self.assertIn("ix_market_bars_ticker_timestamp", mb_indexes)
            finally:
                engine.dispose()

    def test_alembic_lifecycle_foreign_key_enforcement_cascade_and_restrict(
        self,
    ) -> None:
        """
        Verify real engine-level foreign key enforcement with PRAGMA foreign_keys=ON:
        1. Rejecting invalid parent foreign keys on insert.
        2. Rejecting asset deletion when referenced by holdings (RESTRICT).
        3. Cascading user deletion to portfolios and holdings (CASCADE).
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_fk_enforcement.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            command.upgrade(cfg, "head")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    conn.exec_driver_sql("PRAGMA foreign_keys=ON")

                    user_id = str(uuid.uuid4())
                    now_iso = datetime.now(UTC).isoformat()

                    # Insert valid User and Asset
                    conn.execute(
                        sa.text("""
                            INSERT INTO users (id, email, hashed_password, full_name, is_active, role, created_at, updated_at, investor_profile)
                            VALUES (:id, 'fk_test@investai.com', 'h_pw', 'FK User', 1, 'TRADER', :now, :now, 'AGGRESSIVE')
                        """),
                        {"id": user_id, "now": now_iso},
                    )

                    conn.execute(
                        sa.text("""
                            INSERT INTO assets (ticker, name, asset_type, currency, sector, market)
                            VALUES ('GGAL', 'Grupo Financiero Galicia', 'EQUITY', 'ARS', 'FINANCIAL', 'BYMA')
                        """)
                    )

                    portfolio_id = str(uuid.uuid4())
                    conn.execute(
                        sa.text("""
                            INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                            VALUES (:id, :uid, 'FK Portfolio', 'AGGRESSIVE', 50000.0, 100.0, :now)
                        """),
                        {"id": portfolio_id, "uid": user_id, "now": now_iso},
                    )

                    conn.execute(
                        sa.text("""
                            INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, current_price)
                            VALUES (:pid, 'GGAL', 200.0, 3100.0, 3350.0)
                        """),
                        {"pid": portfolio_id},
                    )
                    conn.commit()

                    # Rule 1: Inserting portfolio with non-existent user_id raises IntegrityError
                    with self.assertRaises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                sa.text("""
                                    INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                                    VALUES (:id, :uid, 'Invalid User Portfolio', 'MODERATE', 0.0, 0.0, :now)
                                """),
                                {"id": str(uuid.uuid4()), "uid": str(uuid.uuid4()), "now": now_iso},
                            )

                    # Rule 2: Deleting 'GGAL' asset referenced by holding (RESTRICT) raises IntegrityError
                    with self.assertRaises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                sa.text("DELETE FROM assets WHERE ticker = :ticker"),
                                {"ticker": "GGAL"},
                            )

                    # Rule 3: Deleting user (CASCADE) cascades to delete portfolio and holding
                    conn.execute(
                        sa.text("DELETE FROM users WHERE id = :id"),
                        {"id": user_id},
                    )
                    conn.commit()

                    p_count = conn.execute(sa.text("SELECT COUNT(*) FROM portfolios")).scalar()
                    h_count = conn.execute(sa.text("SELECT COUNT(*) FROM holdings")).scalar()
                    self.assertEqual(p_count, 0, "CASCADE failed: portfolio was not deleted")
                    self.assertEqual(h_count, 0, "CASCADE failed: holding was not deleted")
            finally:
                engine.dispose()

    def test_alembic_lifecycle_unique_constraints_and_jsonb_roundtrip(self) -> None:
        """
        Verify compound and indexed uniqueness enforcement, structured JSON payload
        storage/retrieval, and decimal numeric precision roundtrip.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_constraints.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            command.upgrade(cfg, "head")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    now_iso = datetime.now(UTC).isoformat()
                    u1_id = str(uuid.uuid4())
                    u2_id = str(uuid.uuid4())

                    # Insert initial user
                    conn.execute(
                        sa.text("""
                            INSERT INTO users (id, email, hashed_password, full_name, is_active, role, created_at, updated_at, investor_profile)
                            VALUES (:id, 'unique_test@investai.com', 'h1', 'First User', 1, 'VIEWER', :now, :now, 'MODERATE')
                        """),
                        {"id": u1_id, "now": now_iso},
                    )
                    conn.commit()

                    # Uniqueness 1: Duplicate email must raise IntegrityError
                    with self.assertRaises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                sa.text("""
                                    INSERT INTO users (id, email, hashed_password, full_name, is_active, role, created_at, updated_at, investor_profile)
                                    VALUES (:id, 'unique_test@investai.com', 'h2', 'Second User', 1, 'VIEWER', :now, :now, 'MODERATE')
                                """),
                                {"id": u2_id, "now": now_iso},
                            )

                    # Insert initial market bar
                    bar_ts = "2026-10-15T18:00:00+00:00"
                    conn.execute(
                        sa.text("""
                            INSERT INTO market_bars (ticker, timeframe, timestamp, open_price, high_price, low_price, close_price, volume, vwap, session_type)
                            VALUES ('YPFD', '1d', :ts, 25000.1234, 25500.5678, 24800.0000, 25200.4321, 500000.9876, 25150.0000, 'CORE')
                        """),
                        {"ts": bar_ts},
                    )
                    conn.commit()

                    # Uniqueness 2: Duplicate compound PK (ticker, timeframe, timestamp) must raise IntegrityError
                    with self.assertRaises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                sa.text("""
                                    INSERT INTO market_bars (ticker, timeframe, timestamp, open_price, high_price, low_price, close_price, volume, vwap, session_type)
                                    VALUES ('YPFD', '1d', :ts, 25100.0, 25600.0, 24900.0, 25300.0, 100000.0, 25200.0, 'CORE')
                                """),
                                {"ts": bar_ts},
                            )

                    # Numeric precision verification
                    bar_row = conn.execute(
                        sa.text(
                            "SELECT open_price, high_price, volume FROM market_bars "
                            "WHERE ticker = 'YPFD' AND timeframe = '1d' AND timestamp = :ts"
                        ),
                        {"ts": bar_ts},
                    ).one()
                    self.assertEqual(Decimal(str(bar_row[0])), Decimal("25000.1234"))
                    self.assertEqual(Decimal(str(bar_row[1])), Decimal("25500.5678"))
                    self.assertEqual(Decimal(str(bar_row[2])), Decimal("500000.9876"))

                    # Structured JSON report payload roundtrip
                    port_id = str(uuid.uuid4())
                    conn.execute(
                        sa.text("""
                            INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                            VALUES (:id, :uid, 'Audit Portfolio', 'MODERATE', 0.0, 0.0, :now)
                        """),
                        {"id": port_id, "uid": u1_id, "now": now_iso},
                    )

                    snapshot_id = str(uuid.uuid4())
                    payload_dict = {
                        "rules_evaluated": [
                            {"rule": "MAX_EQUITY_EXPOSURE", "passed": True, "value": 0.65},
                            {"rule": "MIN_LIQUIDITY_BUFFER", "passed": True, "value": 0.05},
                        ],
                        "summary": {"score": 100, "status": "APPROVED"},
                    }
                    conn.execute(
                        sa.text("""
                            INSERT INTO risk_audit_snapshots (id, portfolio_id, compliance_status, total_rules_evaluated, critical_alerts_count, report_payload, notification_status, created_at)
                            VALUES (:id, :pid, 'COMPLIANT', 2, 0, :payload, 'DELIVERED', :now)
                        """),
                        {
                            "id": snapshot_id,
                            "pid": port_id,
                            "payload": json.dumps(payload_dict),
                            "now": now_iso,
                        },
                    )
                    conn.commit()

                    raw_payload = conn.execute(
                        sa.text("SELECT report_payload FROM risk_audit_snapshots WHERE id = :id"),
                        {"id": snapshot_id},
                    ).scalar()
                    recovered = (
                        json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                    )
                    self.assertEqual(recovered["summary"]["status"], "APPROVED")
                    self.assertEqual(len(recovered["rules_evaluated"]), 2)
            finally:
                engine.dispose()

    def test_alembic_lifecycle_transactional_atomicity_on_mid_migration_failure(
        self,
    ) -> None:
        """
        Verify that a failure encountered during migration execution triggers a rollback
        in the migration transaction, leaving zero domain tables committed and no version
        stamped in alembic_version.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_tx_rollback.db"
            db_url = f"sqlite:///{db_path}"
            cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("sqlalchemy.url", db_url)

            orig_run_migrations = MigrationContext.run_migrations

            def faulty_run_migrations(ctx_self: MigrationContext, **kw: Any) -> None:
                orig_migrations_fn = ctx_self._migrations_fn

                def failing_migrations_wrapper(heads: Any, ctx: Any) -> Any:
                    assert orig_migrations_fn is not None
                    for step in orig_migrations_fn(heads, ctx):

                        def failing_step_fn(**k: Any) -> None:
                            raise RuntimeError(
                                "Simulated catastrophic mid-migration hardware fault"
                            )

                        step.migration_fn = failing_step_fn
                        yield step

                ctx_self._migrations_fn = failing_migrations_wrapper
                return orig_run_migrations(ctx_self, **kw)

            with patch.object(MigrationContext, "run_migrations", faulty_run_migrations):
                with self.assertRaises(RuntimeError):
                    command.upgrade(cfg, "head")

            engine = sa.create_engine(db_url)
            try:
                with engine.connect() as conn:
                    inspector = sa.inspect(conn)
                    tables_after_failure = set(inspector.get_table_names())

                    # Verify no domain tables were left created
                    self.assertEqual(
                        _DOMAIN_TABLES & tables_after_failure,
                        set(),
                        "Failure rollback leaked domain tables",
                    )

                    # Verify no revision stamp was recorded
                    mc = MigrationContext.configure(conn)
                    self.assertIsNone(
                        mc.get_current_revision(),
                        "Version was stamped despite migration failure",
                    )

                    if "alembic_version" in tables_after_failure:
                        row_count = conn.execute(
                            sa.text("SELECT COUNT(*) FROM alembic_version")
                        ).scalar()
                        self.assertEqual(row_count, 0)
            finally:
                engine.dispose()


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_002_preflight_backfill_and_reversibility() -> None:
    """
    Certifies migration 002_monetary_numeric_20_8 on a disposable PostgreSQL 16 database:
    1. Upgrade to 001_initial_schema and seed ARS + USD assets, holdings, and orders.
    2. Inject invalid values (negative cash, Infinity) and verify preflight aborts before any ALTER,
       reporting table, column, and row id.
    3. Fix invalid row -> upgrade to 002 -> verify exact NUMERIC(20, 8) types, preserved values,
       USD/ARS currency backfill, and zero-drift (`alembic check`).
    4. Downgrade back to 001 -> verify currency dropped and types reverted to double precision.
    5. Re-upgrade to 002 -> verify clean roundtrip and currency backfill.
    """
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured")

    parsed = make_url(raw_url)
    temp_db = f"investai_l01_mig_{uuid.uuid4().hex[:8]}_test"
    admin_dsn = (
        f"postgresql://{parsed.username}:{parsed.password}"
        f"@{parsed.host}:{parsed.port or 5432}/postgres"
    )
    target_dsn = (
        f"postgresql://{parsed.username}:{parsed.password}"
        f"@{parsed.host}:{parsed.port or 5432}/{temp_db}"
    )
    target_async_url = (
        f"postgresql+asyncpg://{parsed.username}:{parsed.password}"
        f"@{parsed.host}:{parsed.port or 5432}/{temp_db}"
    )

    async def _create_temp_db() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'CREATE DATABASE "{temp_db}"')
        finally:
            await conn.close()

    async def _drop_temp_db() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                temp_db,
            )
            await conn.execute(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)')
        finally:
            await conn.close()

    async def _query(fn: Any) -> Any:
        conn = await asyncpg.connect(target_dsn)
        try:
            return await fn(conn)
        finally:
            await conn.close()

    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", target_async_url.replace("%", "%%"))

    asyncio.run(_create_temp_db())
    try:
        # 1. Upgrade to 001_initial_schema
        command.upgrade(cfg, "001_initial_schema")

        now_dt = datetime.now(UTC)
        user_id = str(uuid.uuid4())
        port_id = str(uuid.uuid4())
        ord_ars_id = str(uuid.uuid4())
        ord_usd_native_id = str(uuid.uuid4())
        ord_usd_asset_id = str(uuid.uuid4())

        async def _seed_001(conn: asyncpg.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO users (id, email, hashed_password, full_name, is_active, role, created_at, updated_at, investor_profile)
                VALUES ($1, 'mig002@investai.com', 'hash', 'Mig User', true, 'TRADER', $2, $2, 'MODERATE')
                """,
                user_id,
                now_dt,
            )
            await conn.execute(
                """
                INSERT INTO assets (ticker, name, asset_type, currency, sector, market, cedear_ratio)
                VALUES
                  ('GGAL', 'Galicia', 'EQUITY', 'ARS', 'FINANCIALS', 'BYMA', NULL),
                  ('AL30D', 'Bono AL30D', 'BOND', 'USD', 'SOVEREIGN', 'BYMA', NULL),
                  ('CUSTUSD', 'Custom USD Bond', 'BOND', 'USD', 'SOVEREIGN', 'BYMA', 10.5)
                """
            )
            await conn.execute(
                """
                INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                VALUES ($1, $2, 'Mig Portfolio', 'MODERATE', -50.0, 2500.25, $3)
                """,
                port_id,
                user_id,
                now_dt,
            )
            await conn.execute(
                """
                INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, current_price)
                VALUES ($1, 'GGAL', 100.0, 1234.56, 1250.75)
                """,
                port_id,
            )
            await conn.execute(
                """
                INSERT INTO rebalance_orders
                  (id, portfolio_id, ticker, side, current_weight, target_weight, delta_amount, estimated_shares, price_used, status, justification, created_at)
                VALUES
                  ($1, $4, 'GGAL', 'BUY', 25.0, 40.0, 15000.0, 12, 1250.0, 'PENDING', 'ARS order', $5),
                  ($2, $4, 'AL30D', 'BUY', 0.0, 20.0, 650.0, 10, 65.0, 'PENDING', 'USD native', $5),
                  ($3, $4, 'CUSTUSD', 'BUY', 0.0, 10.0, 500.0, 5, 100.0, 'PENDING', 'USD asset', $5)
                """,
                ord_ars_id,
                ord_usd_native_id,
                ord_usd_asset_id,
                port_id,
                now_dt,
            )

        asyncio.run(_query(_seed_001))

        # 2. Preflight must abort on negative cash_balance_ars BEFORE any ALTER
        with pytest.raises(RuntimeError) as exc_neg:
            command.upgrade(cfg, "002_monetary_numeric_20_8")
        err_msg = str(exc_neg.value)
        assert "portfolios" in err_msg
        assert "cash_balance_ars" in err_msg
        assert port_id in err_msg

        async def _check_still_001(conn: asyncpg.Connection) -> tuple[str, str]:
            rev = await conn.fetchval("SELECT version_num FROM alembic_version")
            dtype = await conn.fetchval(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_name = 'portfolios' AND column_name = 'cash_balance_ars'
                """
            )
            return str(rev), str(dtype)

        rev_after_abort, dtype_after_abort = asyncio.run(_query(_check_still_001))
        assert rev_after_abort == "001_initial_schema"
        assert dtype_after_abort == "double precision"

        # Also verify preflight aborts on Infinity
        async def _inject_inf(conn: asyncpg.Connection) -> None:
            await conn.execute(
                "UPDATE portfolios SET cash_balance_ars = 'Infinity'::double precision WHERE id = $1",
                port_id,
            )

        asyncio.run(_query(_inject_inf))
        with pytest.raises(RuntimeError) as exc_inf:
            command.upgrade(cfg, "002_monetary_numeric_20_8")
        assert "portfolios" in str(exc_inf.value)
        assert "cash_balance_ars" in str(exc_inf.value)

        # 3. Fix invalid row -> upgrade to 002
        async def _fix_cash(conn: asyncpg.Connection) -> None:
            await conn.execute(
                "UPDATE portfolios SET cash_balance_ars = 100000.50 WHERE id = $1",
                port_id,
            )

        asyncio.run(_query(_fix_cash))
        command.upgrade(cfg, "002_monetary_numeric_20_8")

        async def _verify_002(conn: asyncpg.Connection) -> dict[str, Any]:
            col_info = await conn.fetchrow(
                """
                SELECT data_type, numeric_precision, numeric_scale
                FROM information_schema.columns
                WHERE table_name = 'portfolios' AND column_name = 'cash_balance_ars'
                """
            )
            port_row = await conn.fetchrow(
                "SELECT cash_balance_ars, cash_balance_usd FROM portfolios WHERE id = $1",
                port_id,
            )
            order_rows = await conn.fetch("SELECT id, currency, delta_amount FROM rebalance_orders")
            ratio = await conn.fetchval("SELECT cedear_ratio FROM assets WHERE ticker = 'CUSTUSD'")
            return {
                "col_info": dict(col_info),
                "cash_ars": port_row["cash_balance_ars"],
                "cash_usd": port_row["cash_balance_usd"],
                "orders": {r["id"]: (r["currency"], r["delta_amount"]) for r in order_rows},
                "ratio": ratio,
            }

        state_002 = asyncio.run(_query(_verify_002))
        assert state_002["col_info"]["data_type"] == "numeric"
        assert state_002["col_info"]["numeric_precision"] == 20
        assert state_002["col_info"]["numeric_scale"] == 8
        assert state_002["cash_ars"] == Decimal("100000.50000000")
        assert state_002["cash_usd"] == Decimal("2500.25000000")
        assert state_002["ratio"] == Decimal("10.50000000")
        assert state_002["orders"][ord_ars_id][0] == "ARS"
        assert state_002["orders"][ord_usd_native_id][0] == "USD"
        assert state_002["orders"][ord_usd_asset_id][0] == "USD"

        # 4. Downgrade to 001_initial_schema -> verify types reverted and currency removed
        command.downgrade(cfg, "001_initial_schema")

        async def _verify_downgraded(conn: asyncpg.Connection) -> tuple[str, bool]:
            dtype = await conn.fetchval(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_name = 'portfolios' AND column_name = 'cash_balance_ars'
                """
            )
            has_currency = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'rebalance_orders' AND column_name = 'currency'
                )
                """
            )
            return str(dtype), bool(has_currency)

        dtype_down, has_currency_down = asyncio.run(_query(_verify_downgraded))
        assert dtype_down == "double precision"
        assert has_currency_down is False

        # 5. Re-upgrade to 002 -> verify values and currency backfill survive full roundtrip
        command.upgrade(cfg, "002_monetary_numeric_20_8")
        state_reup = asyncio.run(_query(_verify_002))
        assert state_reup["cash_ars"] == Decimal("100000.50000000")
        assert state_reup["orders"][ord_ars_id][0] == "ARS"
        assert state_reup["orders"][ord_usd_native_id][0] == "USD"
        assert state_reup["orders"][ord_usd_asset_id][0] == "USD"
    finally:
        asyncio.run(_drop_temp_db())


# ----------------------------------------------------------------------------------------------
# L-04: migration locks, bounded wait and the migrator entry point (I4, D2)
# ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _DisposableDatabase:
    """A throwaway PostgreSQL database with the DSN forms the tests need."""

    dsn: str
    async_url: str
    cfg: Config


@contextmanager
def _disposable_postgres(prefix: str) -> Iterator[_DisposableDatabase]:
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL is not configured")

    parsed = make_url(raw_url)
    name = f"{prefix}_{uuid.uuid4().hex[:8]}_test"

    def _dsn(database: str) -> str:
        url = parsed.set(drivername="postgresql", database=database)
        return url.render_as_string(hide_password=False)

    async def _admin(statement: str) -> None:
        conn = await asyncpg.connect(_dsn("postgres"))
        try:
            await conn.execute(statement)
        finally:
            await conn.close()

    async_url = parsed.set(database=name).render_as_string(hide_password=False)
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))

    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    try:
        yield _DisposableDatabase(dsn=_dsn(name), async_url=async_url, cfg=cfg)
    finally:
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


async def _fetchval(dsn: str, query: str) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(query)
    finally:
        await conn.close()


def _alembic_version(dsn: str) -> str | None:
    async def _read() -> str | None:
        if await _fetchval(dsn, "SELECT to_regclass('public.alembic_version')") is None:
            return None
        return await _fetchval(dsn, "SELECT version_num FROM alembic_version")

    return asyncio.run(_read())


def _make_legacy_database(db: _DisposableDatabase) -> None:
    """Unversioned database that matches the 001 schema (what ``create_all`` used to leave)."""
    command.upgrade(db.cfg, BASELINE_REVISION)
    asyncio.run(_fetchval(db.dsn, "DROP TABLE alembic_version"))


def _head_revision(cfg: Config) -> str:
    return ScriptDirectory.from_config(cfg).get_current_head()


@contextmanager
def _held_advisory_lock(dsn: str, key: int) -> Iterator[Callable[[], None]]:
    """Hold a transaction-level advisory lock from a separate session until released."""
    loop = asyncio.new_event_loop()
    conn = loop.run_until_complete(asyncpg.connect(dsn))
    transaction = conn.transaction()
    loop.run_until_complete(transaction.start())
    loop.run_until_complete(conn.execute("SELECT pg_advisory_xact_lock($1)", key))
    released = False

    def _release() -> None:
        nonlocal released
        if not released:
            loop.run_until_complete(transaction.commit())
            released = True

    try:
        yield _release
    finally:
        _release()
        loop.run_until_complete(conn.close())
        loop.close()


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_upgrade_waits_for_the_migration_lock() -> None:
    with _disposable_postgres("investai_l04_lock") as db:
        with _held_advisory_lock(db.dsn, database.MIGRATION_LOCK_KEY) as release:
            with ThreadPoolExecutor(max_workers=1) as executor:
                upgrade = executor.submit(command.upgrade, db.cfg, "head")
                time.sleep(1)
                assert not upgrade.done()
                assert _alembic_version(db.dsn) is None

                release()
                upgrade.result(timeout=30)

        assert _alembic_version(db.dsn) == _head_revision(db.cfg)


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_migrate_to_head_waits_for_the_adoption_lock() -> None:
    with _disposable_postgres("investai_l04_lock") as db:

        async def _scenario() -> None:
            engine = create_async_engine(db.async_url, poolclass=NullPool)
            holder = await asyncpg.connect(db.dsn)
            try:
                transaction = holder.transaction()
                await transaction.start()
                await holder.execute(
                    "SELECT pg_advisory_xact_lock($1)", database.SCHEMA_ADOPTION_LOCK_KEY
                )
                task = asyncio.create_task(database.migrate_to_head(engine))
                await asyncio.sleep(1)
                assert not task.done()

                await transaction.commit()
                await asyncio.wait_for(task, timeout=30)
            finally:
                await holder.close()
                await engine.dispose()

        asyncio.run(_scenario())

        assert _alembic_version(db.dsn) == _head_revision(db.cfg)


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_migrate_to_head_adopts_a_legacy_database_without_self_deadlock() -> None:
    with _disposable_postgres("investai_l04_lock") as db:
        _make_legacy_database(db)

        async def _scenario() -> None:
            engine = create_async_engine(db.async_url, poolclass=NullPool)
            try:
                await asyncio.wait_for(database.migrate_to_head(engine), timeout=10)
            finally:
                await engine.dispose()

        asyncio.run(_scenario())

        assert _alembic_version(db.dsn) == _head_revision(db.cfg)


def _run_migrator(async_url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "app.core.migrate"],
        cwd=_BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": async_url},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_migrator_adopts_a_legacy_database() -> None:
    with _disposable_postgres("investai_l04_lock") as db:
        _make_legacy_database(db)

        result = _run_migrator(db.async_url)

        assert result.returncode == 0, result.stderr
        assert _alembic_version(db.dsn) == _head_revision(db.cfg)


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_migrator_fails_on_a_drifted_database() -> None:
    with _disposable_postgres("investai_l04_lock") as db:
        asyncio.run(_fetchval(db.dsn, "CREATE TABLE portfolios (id INTEGER PRIMARY KEY)"))

        result = _run_migrator(db.async_url)

        assert result.returncode != 0
        assert "differs from the ORM schema" in result.stderr
        assert _alembic_version(db.dsn) is None


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_migration_lock_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MIGRATION_LOCK_TIMEOUT_SECONDS", 1)

    with _disposable_postgres("investai_l04_lock") as db:
        with _held_advisory_lock(db.dsn, database.MIGRATION_LOCK_KEY):
            started = time.monotonic()
            with pytest.raises(DBAPIError, match="lock timeout"):
                command.upgrade(db.cfg, "head")
            assert time.monotonic() - started < 5

        assert _alembic_version(db.dsn) is None


# ----------------------------------------------------------------------------------------------
# L-04 (T-1.2.3): migrations, JSONB and Numeric(20, 8) on a real PostgreSQL 16 (I7)
# ----------------------------------------------------------------------------------------------

_NUMERIC_20_8_COLUMNS = (
    ("portfolios", "cash_balance_ars"),
    ("portfolios", "cash_balance_usd"),
    ("holdings", "quantity"),
    ("holdings", "average_buy_price"),
    ("holdings", "current_price"),
    ("rebalance_orders", "current_weight"),
    ("rebalance_orders", "target_weight"),
    ("rebalance_orders", "delta_amount"),
    ("rebalance_orders", "price_used"),
    ("assets", "cedear_ratio"),
)
_MARKET_BAR_PRICE_COLUMNS = ("open_price", "high_price", "low_price", "close_price", "vwap")
_EXACT_VALUE = Decimal("123456789012.12345678")


def _public_tables(dsn: str) -> set[str]:
    async def _read() -> set[str]:
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        finally:
            await conn.close()
        return {row["tablename"] for row in rows}

    return asyncio.run(_read())


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_full_migration_cycle_has_no_drift_and_no_warnings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # env.py reconfigures logging from alembic.ini, which would detach the capture handler.
    monkeypatch.setattr("logging.config.fileConfig", lambda *args, **kwargs: None)

    with (
        _disposable_postgres("investai_l04_mig") as db,
        warnings.catch_warnings(record=True) as seen,
    ):
        warnings.simplefilter("always", SAWarning)

        command.upgrade(db.cfg, "head")
        command.check(db.cfg)  # raises on any difference between models and schema

        command.downgrade(db.cfg, "base")
        assert not _public_tables(db.dsn) & _DOMAIN_TABLES
        orphan_enums = asyncio.run(
            _fetchval(db.dsn, "SELECT count(*) FROM pg_type WHERE typname = 'userrole'")
        )
        assert orphan_enums == 0

        command.upgrade(db.cfg, "head")
        command.upgrade(db.cfg, "head")
        command.check(db.cfg)
        assert _alembic_version(db.dsn) == _head_revision(db.cfg)

    assert [str(w.message) for w in seen if issubclass(w.category, SAWarning)] == []
    unexpected_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and not (
            r.name == "alembic.migration.008"
            and "extension 'timescaledb' is not available" in r.getMessage()
        )
    ]
    assert unexpected_warnings == []


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_offline_sql_for_002_compiles_the_guarded_conversion() -> None:
    with _disposable_postgres("investai_l04_mig") as db:
        buffer = io.StringIO()
        db.cfg.output_buffer = buffer

        command.upgrade(db.cfg, "001_initial_schema:002_monetary_numeric_20_8", sql=True)

        script = buffer.getvalue()
        for fragment in (
            "DO $$",
            "LOCK TABLE",
            "SET LOCAL lock_timeout = '5s'",
            "::numeric(20, 8)",
            "RESET lock_timeout",
        ):
            assert fragment in script, fragment
        # Offline mode never touches the database.
        assert _alembic_version(db.dsn) is None


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_column_types_match_the_dialect_inventory() -> None:
    with _disposable_postgres("investai_l04_mig") as db:
        command.upgrade(db.cfg, "head")

        async def _read() -> dict[tuple[str, str], asyncpg.Record]:
            conn = await asyncpg.connect(db.dsn)
            try:
                rows = await conn.fetch(
                    """
                    SELECT table_name, column_name, data_type, numeric_precision,
                           numeric_scale, character_maximum_length, is_nullable, column_default
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                    """
                )
            finally:
                await conn.close()
            return {(r["table_name"], r["column_name"]): r for r in rows}

        columns = asyncio.run(_read())

    def _type(table: str, column: str) -> tuple[str, int | None, int | None]:
        row = columns[(table, column)]
        return row["data_type"], row["numeric_precision"], row["numeric_scale"]

    assert columns[("risk_audit_snapshots", "report_payload")]["data_type"] == "jsonb"
    assert columns[("assets", "metrics_payload")]["data_type"] == "json"
    for table, column in _NUMERIC_20_8_COLUMNS:
        assert _type(table, column) == ("numeric", 20, 8), f"{table}.{column}"
    assert columns[("assets", "cedear_ratio")]["is_nullable"] == "YES"
    for column in ("cash_balance_ars", "cash_balance_usd"):
        assert "0" in columns[("portfolios", column)]["column_default"]
    for column in _MARKET_BAR_PRICE_COLUMNS:
        assert _type("market_bars", column) == ("numeric", 20, 8), column
    assert _type("market_bars", "volume") == ("numeric", 24, 4)
    assert ("market_bars", "id") not in columns
    assert columns[("market_bars", "session_type")]["is_nullable"] == "NO"
    assert columns[("assets", "market_calendar")]["is_nullable"] == "NO"
    role = columns[("users", "role")]
    assert (role["data_type"], role["character_maximum_length"]) == ("character varying", 20)

    timestamp_columns = [
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if getattr(column.type, "timezone", False)
    ]
    assert timestamp_columns
    for key in timestamp_columns:
        assert columns[key]["data_type"] == "timestamp with time zone", key


@pytest.mark.integration
@pytest.mark.postgres_only
def test_postgres_native_jsonb_operators_and_exact_decimals() -> None:
    with _disposable_postgres("investai_l04_mig") as db:
        command.upgrade(db.cfg, "head")

        async def _scenario() -> None:
            engine = create_async_engine(db.async_url, poolclass=NullPool)
            try:
                async with AsyncSession(engine, expire_on_commit=False) as session:
                    user = UserModel(email="l04@investai.com", hashed_password="h", full_name="L04")
                    session.add(user)
                    await session.flush()
                    portfolio = PortfolioModel(
                        user_id=str(user.id),
                        name="L04",
                        cash_balance_ars=_EXACT_VALUE,
                        cash_balance_usd=Decimal("0.00000001"),
                    )
                    asset = AssetModel(
                        ticker="GGAL",
                        name="Galicia",
                        asset_type="EQUITY",
                        currency="ARS",
                        sector="FINANCIALS",
                        market="BYMA",
                    )
                    session.add_all([portfolio, asset])
                    await session.flush()
                    session.add_all(
                        [
                            HoldingModel(
                                portfolio_id=portfolio.id,
                                asset_ticker="GGAL",
                                quantity=_EXACT_VALUE,
                                average_buy_price=_EXACT_VALUE,
                                current_price=_EXACT_VALUE,
                            ),
                            RiskAuditSnapshotModel(
                                portfolio_id=portfolio.id,
                                compliance_status="APPROVED",
                                report_payload={"summary": {"status": "APPROVED"}},
                            ),
                        ]
                    )
                    await session.commit()

                async with engine.connect() as conn:
                    matches = await conn.scalar(
                        sa.text(
                            "SELECT count(*) FROM risk_audit_snapshots WHERE report_payload "
                            """@> '{"summary": {"status": "APPROVED"}}'::jsonb """
                            "AND jsonb_typeof(report_payload) = 'object' "
                            "AND jsonb_exists(report_payload, 'summary')"
                        )
                    )
                    assert matches == 1

                async with AsyncSession(engine) as session:
                    stored = await session.get(PortfolioModel, portfolio.id)
                    holding = (await session.scalars(sa.select(HoldingModel))).one()
                    assert stored.cash_balance_ars == _EXACT_VALUE
                    assert stored.cash_balance_usd == Decimal("0.00000001")
                    assert holding.quantity == _EXACT_VALUE
                    assert holding.current_price == _EXACT_VALUE
            finally:
                await engine.dispose()

        asyncio.run(_scenario())
