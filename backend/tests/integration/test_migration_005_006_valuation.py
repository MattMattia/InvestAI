"""
Integration tests for migrations 005_order_type_and_price_unit and
006_normalize_asset_taxonomy (Criterion 4 of docs/designs/L-08b/02-valuacion.md).

Tests SQLite (temporary files) and PostgreSQL (disposable *_test database) for:
- upgrade -> downgrade -> upgrade roundtrip with old-scale seeded data
- 5000 AL30 (790.00 / 1039.67 -> 79000.00 / 103967.00), preserving cost, value, quantity & cash
- 83870 downgrade -> 838.70 (not 838 in SQLite)
- GD35 stored in USD at 70.00 is NOT multiplied and keeps currency='USD' when held;
  unheld GD35 in USD switches to ARS
- TXAR stored as BOND_SOVEREIGN -> EQUITY with price_unit=1 and unchanged value
- TX26 at 1250.00 keeps price, gets price_unit=100 and price_scale_unverified=True;
  AL30 and AL30D are NOT flagged
- metrics_payload strips reference_price and current_price on fixed income
- Active orders (PENDING, CREATED) -> CANCELLED with system reason; EXECUTED untouched;
  cash and holdings untouched
- Downgrade aborts BEFORE writing if non-terminal LIMIT or price_unit=100 orders exist
  (both online and offline PG DO $$); SQLite offline downgrade raises RuntimeError
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine.url import make_url

pytestmark = pytest.mark.integration

_BACKEND_DIR = Path(__file__).resolve().parents[2]
REV_004 = "004_cash_movements"
REV_005 = "005_order_type_and_price_unit"
REV_006 = "006_normalize_asset_taxonomy"


def _sqlite_cfg(db_path: Path) -> Config:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


@contextlib.contextmanager
def _disposable_pg_db() -> Iterator[tuple[Config, str, str]]:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "")
    assert test_db_url, "TEST_DATABASE_URL must be set for postgres_only tests"
    parsed = make_url(test_db_url)
    temp_db = f"investai_m006_{uuid.uuid4().hex[:10]}_test"
    admin_dsn = parsed.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    target_dsn = parsed.set(drivername="postgresql", database=temp_db).render_as_string(
        hide_password=False
    )
    async_url = parsed.set(drivername="postgresql+asyncpg", database=temp_db).render_as_string(
        hide_password=False
    )
    sync_url = parsed.set(drivername="postgresql+psycopg2", database=temp_db).render_as_string(
        hide_password=False
    )

    async def _create() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(f'CREATE DATABASE "{temp_db}"')
        finally:
            await conn.close()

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

    asyncio.run(_create())
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))
    try:
        yield cfg, sync_url, target_dsn
    finally:
        asyncio.run(_drop())


def _seed_pre_005_data(conn: sa.Connection) -> dict[str, str]:
    now = datetime.now(UTC)
    is_pg = conn.dialect.name == "postgresql"
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    ord_pending = str(uuid.uuid4())
    ord_created = str(uuid.uuid4())
    ord_executed = str(uuid.uuid4())

    def _num(v: str) -> Any:
        return Decimal(v) if is_pg else v

    conn.execute(
        sa.text(
            "INSERT INTO users (id, email, hashed_password, full_name, is_active, role, investor_profile, created_at, updated_at) "
            "VALUES (:id, :email, 'hash', 'Mig User', :active, 'TRADER', 'MODERATE', :now, :now)"
        ),
        {
            "id": uid,
            "email": f"m006_{uid[:8]}@test.com",
            "active": True if is_pg else 1,
            "now": now,
        },
    )
    conn.execute(
        sa.text(
            "INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at) "
            "VALUES (:id, :uid, 'Mig Portfolio', 'MODERATE', :ars, :usd, :now)"
        ),
        {"id": pid, "uid": uid, "ars": _num("250000.00"), "usd": _num("1500.00"), "now": now},
    )

    bond_payload = json.dumps(
        {"reference_price": 838.70, "current_price": 838.70, "ytm_tir_pct": 14.85}
    )
    assets = [
        ("AL30", "Bono AL30", "BOND", "ARS", "Sovereign", bond_payload),
        (
            "AL30D",
            "Bono AL30D",
            "BOND",
            "ARS",
            "SOVEREIGN_BOND",
            bond_payload,
        ),  # wrong currency ARS -> USD
        (
            "GD35",
            "Bono GD35 USD",
            "BOND",
            "USD",
            "Sovereign",
            bond_payload,
        ),  # held in USD -> keep USD & do not *100
        ("GD30", "Bono GD30", "BOND", "ARS", "Sovereign", bond_payload),  # for 83870 -> 838.70 test
        (
            "TXAR",
            "Ternium",
            "BOND_SOVEREIGN",
            "ARS",
            "MATERIALS",
            None,
        ),  # misclassified -> EQUITY, u=1
        (
            "TX26",
            "Boncer TX26",
            "BOND",
            "ARS",
            "Sovereign",
            bond_payload,
        ),  # peso bond -> unverified=True
        ("SHEL", "Shell", "TREASURY_BILL", "ARS", "ENERGY", None),  # misclassified -> UNKNOWN, u=1
        (
            "SUPV",
            "Supervielle",
            "TREASURY_BILL",
            "ARS",
            "Financials",
            None,
        ),  # local equity -> EQUITY, u=1
    ]
    for ticker, name, atype, curr, sec, payload in assets:
        conn.execute(
            sa.text(
                "INSERT INTO assets (ticker, name, asset_type, currency, sector, market, metrics_payload) "
                "VALUES (:t, :n, :at, :c, :s, 'BYMA', :p)"
            ),
            {"t": ticker, "n": name, "at": atype, "c": curr, "s": sec, "p": payload},
        )

    holdings = [
        ("AL30", _num("5000"), _num("790.00"), _num("1039.67")),
        ("AL30D", _num("1000"), _num("65.00"), _num("68.45")),
        ("GD35", _num("500"), _num("68.00"), _num("70.00")),
        ("GD30", _num("1000"), _num("838.70"), _num("838.70")),
        ("TXAR", _num("200"), _num("900.00"), _num("950.00")),
        ("TX26", _num("1000"), _num("1200.00"), _num("1250.00")),
    ]
    for ticker, qty, avg_p, cur_p in holdings:
        conn.execute(
            sa.text(
                "INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, current_price) "
                "VALUES (:pid, :t, :q, :avg, :cur)"
            ),
            {"pid": pid, "t": ticker, "q": qty, "avg": avg_p, "cur": cur_p},
        )

    for oid, status_val in (
        (ord_pending, "PENDING"),
        (ord_created, "CREATED"),
        (ord_executed, "EXECUTED"),
    ):
        conn.execute(
            sa.text(
                "INSERT INTO rebalance_orders ("
                "id, portfolio_id, ticker, side, currency, current_weight, target_weight, "
                "delta_amount, estimated_shares, price_used, status, justification, created_at"
                ") VALUES (:id, :pid, 'AL30', 'BUY', 'ARS', 0, 0, 83870, 100, 838.70, :st, 'old order', :now)"
            ),
            {"id": oid, "pid": pid, "st": status_val, "now": now},
        )
    conn.commit()
    return {
        "uid": uid,
        "pid": pid,
        "ord_pending": ord_pending,
        "ord_created": ord_created,
        "ord_executed": ord_executed,
    }


def _assert_upgraded_state(conn: sa.Connection, ids: dict[str, str]) -> None:
    assets = {
        r[0]: {
            "asset_type": r[1],
            "currency": r[2],
            "sector": r[3],
            "price_unit": r[4],
            "payload": r[5],
        }
        for r in conn.execute(
            sa.text(
                "SELECT ticker, asset_type, currency, sector, price_unit, metrics_payload FROM assets"
            )
        ).fetchall()
    }
    assert assets["AL30"]["asset_type"] == "BOND_SOVEREIGN"
    assert assets["AL30"]["sector"] == "GOVERNMENT"
    assert assets["AL30"]["price_unit"] == 100
    al30_payload = (
        json.loads(assets["AL30"]["payload"])
        if isinstance(assets["AL30"]["payload"], str)
        else assets["AL30"]["payload"]
    )
    assert "reference_price" not in al30_payload
    assert "current_price" not in al30_payload
    assert al30_payload["ytm_tir_pct"] == 14.85

    assert assets["AL30D"]["currency"] == "USD"
    assert assets["AL30D"]["price_unit"] == 100
    assert assets["GD35"]["currency"] == "USD"  # held -> NOT switched to ARS
    assert assets["TXAR"]["asset_type"] == "EQUITY"
    assert assets["TXAR"]["sector"] == "BASIC_MATERIALS"
    assert assets["TXAR"]["price_unit"] == 1
    assert assets["TX26"]["asset_type"] == "BOND_SOVEREIGN"
    assert assets["TX26"]["price_unit"] == 100
    assert assets["SHEL"]["asset_type"] == "UNKNOWN"
    assert assets["SHEL"]["price_unit"] == 1
    assert assets["SUPV"]["asset_type"] == "EQUITY"
    assert assets["SUPV"]["sector"] == "FINANCIAL_SERVICES"
    assert assets["SUPV"]["price_unit"] == 1

    holdings = {
        r[0]: {
            "qty": Decimal(str(r[1])),
            "avg": Decimal(str(r[2])),
            "cur": Decimal(str(r[3])),
            "unv": bool(r[4]),
        }
        for r in conn.execute(
            sa.text(
                "SELECT asset_ticker, quantity, average_buy_price, current_price, price_scale_unverified "
                "FROM holdings WHERE portfolio_id = :pid"
            ),
            {"pid": ids["pid"]},
        ).fetchall()
    }
    # AL30: 790.00 -> 79000.00, 1039.67 -> 103967.00, cost/val invariant, unverified=False
    assert holdings["AL30"]["qty"] == Decimal("5000")
    assert holdings["AL30"]["avg"] == Decimal("79000")
    assert holdings["AL30"]["cur"] == Decimal("103967")
    assert (holdings["AL30"]["qty"] / Decimal("100")) * holdings["AL30"]["avg"] == Decimal(
        "3950000"
    )
    assert (holdings["AL30"]["qty"] / Decimal("100")) * holdings["AL30"]["cur"] == Decimal(
        "5198350"
    )
    assert holdings["AL30"]["unv"] is False

    # AL30D: unchanged, unverified=False
    assert holdings["AL30D"]["cur"] == Decimal("68.45")
    assert holdings["AL30D"]["unv"] is False

    # GD35 in USD: NOT multiplied
    assert holdings["GD35"]["avg"] == Decimal("68")
    assert holdings["GD35"]["cur"] == Decimal("70")

    # GD30: 838.70 -> 83870
    assert holdings["GD30"]["cur"] == Decimal("83870")

    # TXAR: unchanged value
    assert holdings["TXAR"]["avg"] == Decimal("900")
    assert holdings["TXAR"]["cur"] == Decimal("950")
    assert holdings["TXAR"]["unv"] is False

    # TX26: price unchanged, flagged unverified
    assert holdings["TX26"]["cur"] == Decimal("1250")
    assert holdings["TX26"]["unv"] is True

    # Cash untouched
    cash_ars, cash_usd = conn.execute(
        sa.text("SELECT cash_balance_ars, cash_balance_usd FROM portfolios WHERE id = :pid"),
        {"pid": ids["pid"]},
    ).one()
    assert Decimal(str(cash_ars)) == Decimal("250000")
    assert Decimal(str(cash_usd)) == Decimal("1500")

    # Orders: PENDING and CREATED -> CANCELLED with reason; EXECUTED untouched
    orders = {
        r[0]: (r[1], r[2])
        for r in conn.execute(
            sa.text(
                "SELECT id, status, justification FROM rebalance_orders WHERE portfolio_id = :pid"
            ),
            {"pid": ids["pid"]},
        ).fetchall()
    }
    assert orders[ids["ord_pending"]][0] == "CANCELLED"
    assert "actualización de precios del sistema" in orders[ids["ord_pending"]][1]
    assert orders[ids["ord_created"]][0] == "CANCELLED"
    assert "actualización de precios del sistema" in orders[ids["ord_created"]][1]
    assert orders[ids["ord_executed"]][0] == "EXECUTED"
    conn.rollback()


def _run_roundtrip_and_guards(cfg: Config, sync_url: str) -> None:
    command.upgrade(cfg, REV_004)
    engine = sa.create_engine(sync_url)
    try:
        with engine.connect() as conn:
            ids = _seed_pre_005_data(conn)

        # Upgrade 004 -> 006
        command.upgrade(cfg, REV_006)
        with engine.connect() as conn:
            _assert_upgraded_state(conn, ids)

        # Insert an active LIMIT order -> downgrade 006 must abort WITHOUT changing data
        limit_ord_id = str(uuid.uuid4())
        with engine.connect() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO rebalance_orders ("
                    "id, portfolio_id, ticker, side, currency, order_type, limit_price, "
                    "current_weight, target_weight, delta_amount, estimated_shares, price_used, "
                    "status, justification, created_at"
                    ") VALUES ("
                    ":id, :pid, 'TXAR', 'BUY', 'ARS', 'LIMIT', 900.00, 0, 0, 9000, 10, 900.00, "
                    "'CREATED', 'limit guard test', :now)"
                ),
                {"id": limit_ord_id, "pid": ids["pid"], "now": datetime.now(UTC)},
            )
            conn.commit()

        with pytest.raises(RuntimeError, match="LIMIT|price_unit|órdenes|orders"):
            command.downgrade(cfg, REV_005)

        # Cancel the LIMIT order, then test active price_unit=100 MARKET order also blocks 006 downgrade
        bond_ord_id = str(uuid.uuid4())
        with engine.connect() as conn:
            # Verify data was NOT modified on abort
            gd30_cur = Decimal(
                str(
                    conn.execute(
                        sa.text("SELECT current_price FROM holdings WHERE asset_ticker = 'GD30'")
                    ).scalar_one()
                )
            )
            assert gd30_cur == Decimal("83870")
            conn.execute(
                sa.text("UPDATE rebalance_orders SET status = 'CANCELLED' WHERE id = :id"),
                {"id": limit_ord_id},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO rebalance_orders ("
                    "id, portfolio_id, ticker, side, currency, order_type, limit_price, "
                    "current_weight, target_weight, delta_amount, estimated_shares, price_used, "
                    "status, justification, created_at"
                    ") VALUES ("
                    ":id, :pid, 'AL30', 'BUY', 'ARS', 'MARKET', NULL, 0, 0, 83870, 100, 83870.00, "
                    "'CREATED', 'bond market guard test', :now)"
                ),
                {"id": bond_ord_id, "pid": ids["pid"], "now": datetime.now(UTC)},
            )
            conn.commit()

        with pytest.raises(RuntimeError, match="LIMIT|price_unit|órdenes|orders"):
            command.downgrade(cfg, REV_005)

        with engine.connect() as conn:
            conn.execute(
                sa.text("UPDATE rebalance_orders SET status = 'CANCELLED' WHERE id = :id"),
                {"id": bond_ord_id},
            )
            conn.commit()

        # Downgrade 006 -> 005: verify 83870 -> 838.70 (exact, not 838!)
        command.downgrade(cfg, REV_005)
        with engine.connect() as conn:
            gd30_down = Decimal(
                str(
                    conn.execute(
                        sa.text("SELECT current_price FROM holdings WHERE asset_ticker = 'GD30'")
                    ).scalar_one()
                )
            )
            assert gd30_down == Decimal("838.7")
            al30_avg, al30_cur = conn.execute(
                sa.text(
                    "SELECT average_buy_price, current_price FROM holdings WHERE asset_ticker = 'AL30'"
                )
            ).one()
            assert Decimal(str(al30_avg)) == Decimal("790")
            assert Decimal(str(al30_cur)) == Decimal("1039.67")

            # Verify 005 downgrade also blocks on active LIMIT order
            limit_005_id = str(uuid.uuid4())
            conn.execute(
                sa.text(
                    "INSERT INTO rebalance_orders ("
                    "id, portfolio_id, ticker, side, currency, order_type, limit_price, "
                    "current_weight, target_weight, delta_amount, estimated_shares, price_used, "
                    "status, justification, created_at"
                    ") VALUES ("
                    ":id, :pid, 'TXAR', 'BUY', 'ARS', 'LIMIT', 900.00, 0, 0, 9000, 10, 900.00, "
                    "'CREATED', 'limit 005 guard', :now)"
                ),
                {"id": limit_005_id, "pid": ids["pid"], "now": datetime.now(UTC)},
            )
            conn.commit()

        with pytest.raises(RuntimeError, match="LIMIT"):
            command.downgrade(cfg, REV_004)

        with engine.connect() as conn:
            conn.execute(
                sa.text("UPDATE rebalance_orders SET status = 'CANCELLED' WHERE id = :id"),
                {"id": limit_005_id},
            )
            conn.commit()

        # Downgrade 005 -> 004, then re-upgrade 004 -> 006
        command.downgrade(cfg, REV_004)
        command.upgrade(cfg, REV_006)
        with engine.connect() as conn:
            _assert_upgraded_state(conn, ids)
    finally:
        engine.dispose()


def test_migrations_005_006_sqlite_full_roundtrip_and_guards(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_005_006.db"
    cfg = _sqlite_cfg(db_path)
    _run_roundtrip_and_guards(cfg, f"sqlite:///{db_path.as_posix()}")


def test_migrations_005_006_offline_sql_pg_and_sqlite_downgrade_rejection() -> None:
    pg_cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    pg_cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/investai_test",
    )

    out_up = io.StringIO()
    with contextlib.redirect_stdout(out_up):
        command.upgrade(pg_cfg, f"{REV_004}:{REV_006}", sql=True)
    up_sql = out_up.getvalue()
    assert "SET LOCAL lock_timeout = '5s'" in up_sql
    assert "price_unit" in up_sql
    assert "price_scale_unverified" in up_sql
    assert "order_type" in up_sql
    assert "limit_price" in up_sql

    out_down = io.StringIO()
    with contextlib.redirect_stdout(out_down):
        command.downgrade(pg_cfg, f"{REV_006}:{REV_004}", sql=True)
    down_sql = out_down.getvalue()
    assert "DO $$" in down_sql
    assert "RAISE EXCEPTION" in down_sql

    sqlite_cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    sqlite_cfg.set_main_option("sqlalchemy.url", "sqlite:///ignored_offline.db")
    with pytest.raises(RuntimeError, match="SQLite"):
        with contextlib.redirect_stdout(io.StringIO()):
            command.downgrade(sqlite_cfg, f"{REV_006}:{REV_005}", sql=True)


def test_migration_006_unheld_gd35_in_usd_switches_to_ars(tmp_path: Path) -> None:
    db_path = tmp_path / "unheld_gd35.db"
    cfg = _sqlite_cfg(db_path)
    command.upgrade(cfg, REV_004)
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO assets (ticker, name, asset_type, currency, sector, market) "
                    "VALUES ('GD35', 'Bono GD35', 'BOND', 'USD', 'Sovereign', 'BYMA')"
                )
            )
            conn.commit()
        command.upgrade(cfg, REV_006)
        with engine.connect() as conn:
            curr = conn.execute(
                sa.text("SELECT currency FROM assets WHERE ticker = 'GD35'")
            ).scalar_one()
            assert curr == "ARS"
    finally:
        engine.dispose()


@pytest.mark.postgres_only
def test_migrations_005_006_postgresql_full_roundtrip_and_guards() -> None:
    with _disposable_pg_db() as (cfg, sync_url, _dsn):
        _run_roundtrip_and_guards(cfg, sync_url)
