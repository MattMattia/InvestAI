"""Integration tests for L-36 T-6.1.2: SQLite FK guard in env.py and migration 003."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import sqlite3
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
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.integration

_BACKEND_DIR = Path(__file__).resolve().parents[2]
REV_001 = "001_initial_schema"
REV_002 = "002_monetary_numeric_20_8"
REV_003 = "003_b2b_organizations"
HEAD_REVISION = "004_cash_movements"


def _sqlite_alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _seed_001_rows(conn: sa.Connection) -> dict[str, str]:
    now = datetime.now(UTC)
    user_id = str(uuid.uuid4())
    p1_id = str(uuid.uuid4())
    p2_id = str(uuid.uuid4())
    order_id = str(uuid.uuid4())
    snap_id = str(uuid.uuid4())

    conn.execute(
        sa.text(
            """
            INSERT INTO users (id, email, hashed_password, full_name, is_active, role, investor_profile, created_at, updated_at)
            VALUES (:id, :email, 'hash', 'Test User', 1, 'TRADER', 'MODERATE', :now, :now)
            """
        ),
        {"id": user_id, "email": f"{user_id}@example.com", "now": now},
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO assets (ticker, name, asset_type, currency, sector, market)
            VALUES ('GGAL', 'Grupo Financiero Galicia', 'STOCK', 'ARS', 'FINANCIALS', 'BYMA')
            """
        )
    )
    for pid, name, ars, usd in (
        (p1_id, "Retail Uno", 100000.125, 2500.5),
        (p2_id, "Retail Dos", 50000.0, 0.0),
    ):
        conn.execute(
            sa.text(
                """
                INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                VALUES (:id, :uid, :name, 'MODERATE', :ars, :usd, :now)
                """
            ),
            {"id": pid, "uid": user_id, "name": name, "ars": ars, "usd": usd, "now": now},
        )
    for pid, qty in ((p1_id, 10.0), (p2_id, 25.0)):
        conn.execute(
            sa.text(
                """
                INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, current_price)
                VALUES (:pid, 'GGAL', :qty, 4500.25, 5100.75)
                """
            ),
            {"pid": pid, "qty": qty},
        )
    conn.execute(
        sa.text(
            """
            INSERT INTO rebalance_orders (
                id, portfolio_id, ticker, side, current_weight, target_weight,
                delta_amount, estimated_shares, price_used, status, justification, created_at
            )
            VALUES (
                :id, :pid, 'GGAL', 'BUY', 0.25, 0.5, 10201.5, 2, 5100.75, 'PENDING', 'test', :now
            )
            """
        ),
        {"id": order_id, "pid": p1_id, "now": now},
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO risk_audit_snapshots (
                id, portfolio_id, compliance_status, total_rules_evaluated,
                critical_alerts_count, report_payload, notification_status, created_at
            )
            VALUES (:id, :pid, 'PASS', 5, 0, '{"ok": true}', 'EVALUATED', :now)
            """
        ),
        {"id": snap_id, "pid": p1_id, "now": now},
    )
    conn.commit()
    return {
        "user_id": user_id,
        "p1_id": p1_id,
        "p2_id": p2_id,
        "order_id": order_id,
        "snap_id": snap_id,
    }


def _seed_002_exact_rows(conn: sa.Connection) -> dict[str, str]:
    """Seed 2 portfolios, 2 holdings, 1 order, 1 snapshot at revision 002 with 8-dp decimals."""
    now = datetime.now(UTC)
    user_id = str(uuid.uuid4())
    p1_id = str(uuid.uuid4())
    p2_id = str(uuid.uuid4())
    order_id = str(uuid.uuid4())
    snap_id = str(uuid.uuid4())
    is_pg = conn.dialect.name == "postgresql"

    def _num(val: str) -> Any:
        return Decimal(val) if is_pg else val

    conn.execute(
        sa.text(
            """
            INSERT INTO users (id, email, hashed_password, full_name, is_active, role, investor_profile, created_at, updated_at)
            VALUES (:id, :email, 'hash', 'Retail Exact', :active, 'TRADER', 'MODERATE', :now, :now)
            """
        ),
        {
            "id": user_id,
            "email": f"{user_id}@example.com",
            "active": True if is_pg else 1,
            "now": now,
        },
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO assets (ticker, name, asset_type, currency, sector, market, cedear_ratio)
            VALUES ('GGAL', 'Grupo Financiero Galicia', 'STOCK', 'ARS', 'FINANCIALS', 'BYMA', :ratio)
            """
        ),
        {"ratio": _num("10.12345678")},
    )
    for pid, name, ars, usd in (
        (p1_id, "Retail Uno", _num("100000.12345678"), _num("2500.87654321")),
        (p2_id, "Retail Dos", _num("50000.00000001"), _num("0.00000000")),
    ):
        conn.execute(
            sa.text(
                """
                INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                VALUES (:id, :uid, :name, 'MODERATE', :ars, :usd, :now)
                """
            ),
            {"id": pid, "uid": user_id, "name": name, "ars": ars, "usd": usd, "now": now},
        )
    for pid, qty in ((p1_id, _num("10.00000000")), (p2_id, _num("25.50000000"))):
        conn.execute(
            sa.text(
                """
                INSERT INTO holdings (portfolio_id, asset_ticker, quantity, average_buy_price, current_price)
                VALUES (:pid, 'GGAL', :qty, :avg, :cur)
                """
            ),
            {"pid": pid, "qty": qty, "avg": _num("4500.12345678"), "cur": _num("5100.87654321")},
        )
    conn.execute(
        sa.text(
            """
            INSERT INTO rebalance_orders (
                id, portfolio_id, ticker, side, currency, current_weight, target_weight,
                delta_amount, estimated_shares, price_used, status, justification, created_at
            )
            VALUES (
                :id, :pid, 'GGAL', 'BUY', 'ARS', :cw, :tw, :da, 2, :pu, 'PENDING', 'test-exact', :now
            )
            """
        ),
        {
            "id": order_id,
            "pid": p1_id,
            "cw": _num("0.12345678"),
            "tw": _num("0.50000000"),
            "da": _num("10201.75308642"),
            "pu": _num("5100.87654321"),
            "now": now,
        },
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO risk_audit_snapshots (
                id, portfolio_id, compliance_status, total_rules_evaluated,
                critical_alerts_count, report_payload, notification_status, created_at
            )
            VALUES (:id, :pid, 'PASS', 5, 0, '{"ok": true}', 'EVALUATED', :now)
            """
        ),
        {"id": snap_id, "pid": p1_id, "now": now},
    )
    conn.commit()
    return {
        "user_id": user_id,
        "p1_id": p1_id,
        "p2_id": p2_id,
        "order_id": order_id,
        "snap_id": snap_id,
    }


def _row_counts(conn: sa.Connection) -> tuple[int, int, int, int]:
    return (
        int(conn.execute(sa.text("SELECT COUNT(*) FROM portfolios")).scalar_one()),
        int(conn.execute(sa.text("SELECT COUNT(*) FROM holdings")).scalar_one()),
        int(conn.execute(sa.text("SELECT COUNT(*) FROM rebalance_orders")).scalar_one()),
        int(conn.execute(sa.text("SELECT COUNT(*) FROM risk_audit_snapshots")).scalar_one()),
    )


def _snapshot_values(conn: sa.Connection) -> dict[str, Any]:
    """Every row and column of the pre-003 tables; organization_id is the only column 003 adds."""
    values: dict[str, Any] = {"counts": _row_counts(conn)}
    inspector = sa.inspect(conn)
    for table in (
        "users",
        "assets",
        "portfolios",
        "holdings",
        "rebalance_orders",
        "risk_audit_snapshots",
    ):
        columns = sorted(
            c["name"] for c in inspector.get_columns(table) if c["name"] != "organization_id"
        )
        rows = conn.execute(
            sa.select(*map(sa.column, columns)).select_from(sa.table(table))
        ).fetchall()
        values[table] = (columns, sorted(repr(tuple(row)) for row in rows))
    conn.rollback()
    return values


# Spec 02, section 2: name -> (columns, referred table, referred columns, ON DELETE).
_EXPECTED_FOREIGN_KEYS: dict[str, dict[str, tuple[list[str], str, list[str], str]]] = {
    "organizations": {},
    "org_memberships": {
        "fk_org_memberships_organization_id_organizations": (
            ["organization_id"],
            "organizations",
            ["id"],
            "RESTRICT",
        ),
        "fk_org_memberships_user_id_users": (["user_id"], "users", ["id"], "RESTRICT"),
        "fk_org_memberships_invited_by_user_id_users": (
            ["invited_by_user_id"],
            "users",
            ["id"],
            "SET NULL",
        ),
        "fk_org_memberships_org_advisor": (
            ["organization_id", "assigned_advisor_id"],
            "org_memberships",
            ["organization_id", "id"],
            "RESTRICT",
        ),
    },
    "portfolios": {
        "fk_portfolios_user_id_users": (["user_id"], "users", ["id"], "CASCADE"),
        "fk_portfolios_organization_id_organizations": (
            ["organization_id"],
            "organizations",
            ["id"],
            "RESTRICT",
        ),
        "fk_portfolios_org_user_membership": (
            ["organization_id", "user_id"],
            "org_memberships",
            ["organization_id", "user_id"],
            "RESTRICT",
        ),
    },
    "risk_audit_snapshots": {
        "fk_risk_audit_snapshots_portfolio_id_portfolios": (
            ["portfolio_id"],
            "portfolios",
            ["id"],
            "CASCADE",
        ),
        "fk_risk_audit_snapshots_organization_id_organizations": (
            ["organization_id"],
            "organizations",
            ["id"],
            "RESTRICT",
        ),
        "fk_risk_audit_snapshots_org_portfolio": (
            ["organization_id", "portfolio_id"],
            "portfolios",
            ["organization_id", "id"],
            "CASCADE",
        ),
    },
}
_EXPECTED_UNIQUES: dict[str, dict[str, list[str]]] = {
    "organizations": {"uq_organizations_slug": ["slug"]},
    "org_memberships": {
        "uq_org_memberships_org_user": ["organization_id", "user_id"],
        "uq_org_memberships_org_id": ["organization_id", "id"],
    },
    "portfolios": {"uq_portfolios_org_id": ["organization_id", "id"]},
    "risk_audit_snapshots": {},
}
_EXPECTED_INDEXES: dict[str, dict[str, list[str]]] = {
    "organizations": {},
    "org_memberships": {
        "ix_org_memberships_user_status": ["user_id", "status"],
        "ix_org_memberships_org_role_status": ["organization_id", "org_role", "status"],
        "ix_org_memberships_org_advisor": ["organization_id", "assigned_advisor_id"],
    },
    "portfolios": {
        "ix_portfolios_user_id": ["user_id"],
        "ix_portfolios_org_user": ["organization_id", "user_id"],
        "ix_portfolios_org_updated_at": ["organization_id", "updated_at"],
    },
    "risk_audit_snapshots": {
        "ix_risk_audit_snapshots_portfolio_id": ["portfolio_id"],
        "ix_risk_audit_snapshots_org_portfolio_created": [
            "organization_id",
            "portfolio_id",
            "created_at",
        ],
    },
}


def _assert_schema_matches_spec(conn: sa.Connection) -> None:
    inspector = sa.inspect(conn)
    for table, expected_fks in _EXPECTED_FOREIGN_KEYS.items():
        foreign_keys = {
            fk["name"]: (
                fk["constrained_columns"],
                fk["referred_table"],
                fk["referred_columns"],
                fk["options"].get("ondelete"),
            )
            for fk in inspector.get_foreign_keys(table)
        }
        uniques = {u["name"]: u["column_names"] for u in inspector.get_unique_constraints(table)}
        indexes = {
            i["name"]: i["column_names"]
            for i in inspector.get_indexes(table)
            if not i.get("duplicates_constraint")
        }
        assert foreign_keys == expected_fks, table
        assert uniques == _EXPECTED_UNIQUES[table], table
        assert indexes == _EXPECTED_INDEXES[table], table
    checks = {c["name"] for c in inspector.get_check_constraints("org_memberships")}
    assert checks == {"ck_org_memberships_advisor_only_for_client"}
    conn.rollback()


def _assert_rejected(
    conn: sa.Connection, constraint: str, statement: str, params: dict[str, Any]
) -> None:
    """The statement must fail because of ``constraint``, not for any other integrity error."""
    if conn.dialect.name == "postgresql" or constraint.startswith("ck_"):
        expected = constraint
    else:  # SQLite does not name foreign key or unique constraints in its errors
        expected = "UNIQUE" if constraint.startswith("uq_") else "FOREIGN KEY"
    with pytest.raises(IntegrityError, match=expected):
        conn.execute(sa.text(statement), params)
    conn.rollback()


def _exercise_b2b_constraints(conn: sa.Connection) -> None:
    """Verify every DB-guaranteed invariant from spec 02 section 3 on an open connection."""
    now = datetime.now(UTC)
    is_pg = conn.dialect.name == "postgresql"
    active_val: Any = True if is_pg else 1

    org_a = str(uuid.uuid4())
    org_b = str(uuid.uuid4())
    u_admin = str(uuid.uuid4())
    u_adv_a = str(uuid.uuid4())
    u_adv_b = str(uuid.uuid4())
    u_client = str(uuid.uuid4())
    u_outsider = str(uuid.uuid4())

    for uid, slug in (
        (u_admin, "admin"),
        (u_adv_a, "adva"),
        (u_adv_b, "advb"),
        (u_client, "client"),
        (u_outsider, "out"),
    ):
        conn.execute(
            sa.text(
                """
                INSERT INTO users (id, email, hashed_password, full_name, is_active, role, investor_profile, created_at, updated_at)
                VALUES (:id, :email, 'hash', :name, :active, 'TRADER', 'MODERATE', :now, :now)
                """
            ),
            {
                "id": uid,
                "email": f"{slug}-{uid[:8]}@example.com",
                "name": slug,
                "active": active_val,
                "now": now,
            },
        )

    for oid, slug in ((org_a, f"org-a-{org_a[:6]}"), (org_b, f"org-b-{org_b[:6]}")):
        conn.execute(
            sa.text(
                """
                INSERT INTO organizations (id, name, slug, is_active, created_at, updated_at)
                VALUES (:id, :name, :slug, :active, :now, :now)
                """
            ),
            {"id": oid, "name": slug, "slug": slug, "active": active_val, "now": now},
        )

    m_adv_a = str(uuid.uuid4())
    m_adv_b = str(uuid.uuid4())
    m_client = str(uuid.uuid4())
    m_admin = str(uuid.uuid4())

    conn.execute(
        sa.text(
            """
            INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, created_at, updated_at)
            VALUES
                (:m_admin, :org_a, :u_admin, 'ORG_ADMIN', 'ACTIVE', :now, :now),
                (:m_adv_a, :org_a, :u_adv_a, 'ADVISOR', 'ACTIVE', :now, :now),
                (:m_adv_b, :org_b, :u_adv_b, 'ADVISOR', 'ACTIVE', :now, :now)
            """
        ),
        {
            "m_admin": m_admin,
            "m_adv_a": m_adv_a,
            "m_adv_b": m_adv_b,
            "org_a": org_a,
            "org_b": org_b,
            "u_admin": u_admin,
            "u_adv_a": u_adv_a,
            "u_adv_b": u_adv_b,
            "now": now,
        },
    )
    conn.commit()

    # 1. CHECK: non-CLIENT cannot have assigned_advisor_id
    _assert_rejected(
        conn,
        "ck_org_memberships_advisor_only_for_client",
        """
                INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, assigned_advisor_id, created_at, updated_at)
                VALUES (:id, :org_a, :u_out, 'AUDITOR', 'ACTIVE', :adv, :now, :now)
                """,
        {
            "id": str(uuid.uuid4()),
            "org_a": org_a,
            "u_out": u_outsider,
            "adv": m_adv_a,
            "now": now,
        },
    )

    # 2. CHECK: CLIENT cannot be assigned to self
    self_id = str(uuid.uuid4())
    _assert_rejected(
        conn,
        "ck_org_memberships_advisor_only_for_client",
        """
                INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, assigned_advisor_id, created_at, updated_at)
                VALUES (:id, :org_a, :u_out, 'CLIENT', 'ACTIVE', :id, :now, :now)
                """,
        {"id": self_id, "org_a": org_a, "u_out": u_outsider, "now": now},
    )

    # 3. Composite FK: advisor from org_b cannot be assigned to CLIENT in org_a
    _assert_rejected(
        conn,
        "fk_org_memberships_org_advisor",
        """
                INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, assigned_advisor_id, created_at, updated_at)
                VALUES (:id, :org_a, :u_client, 'CLIENT', 'ACTIVE', :adv_b, :now, :now)
                """,
        {"id": m_client, "org_a": org_a, "u_client": u_client, "adv_b": m_adv_b, "now": now},
    )

    # Valid CLIENT in org_a assigned to advisor in org_a
    conn.execute(
        sa.text(
            """
            INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, assigned_advisor_id, created_at, updated_at)
            VALUES (:id, :org_a, :u_client, 'CLIENT', 'ACTIVE', :adv_a, :now, :now)
            """
        ),
        {"id": m_client, "org_a": org_a, "u_client": u_client, "adv_a": m_adv_a, "now": now},
    )
    conn.commit()

    # 4. Composite FK: B2B portfolio owner must be member of that organization
    _assert_rejected(
        conn,
        "fk_portfolios_org_user_membership",
        """
                INSERT INTO portfolios (id, user_id, organization_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
                VALUES (:pid, :u_out, :org_a, 'Bad Org Portfolio', 'MODERATE', 0, 0, :now)
                """,
        {"pid": str(uuid.uuid4()), "u_out": u_outsider, "org_a": org_a, "now": now},
    )

    # Valid B2B portfolio for member u_client in org_a
    b2b_pid = str(uuid.uuid4())
    conn.execute(
        sa.text(
            """
            INSERT INTO portfolios (id, user_id, organization_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
            VALUES (:pid, :u_client, :org_a, 'Org A Client Portfolio', 'MODERATE', 100, 0, :now)
            """
        ),
        {"pid": b2b_pid, "u_client": u_client, "org_a": org_a, "now": now},
    )
    conn.commit()

    # 5. Composite FK: snapshot organization_id must match portfolio's organization_id
    _assert_rejected(
        conn,
        "fk_risk_audit_snapshots_org_portfolio",
        """
                INSERT INTO risk_audit_snapshots (
                    id, portfolio_id, organization_id, compliance_status, total_rules_evaluated,
                    critical_alerts_count, report_payload, notification_status, created_at
                )
                VALUES (:sid, :pid, :org_b, 'PASS', 1, 0, '{}', 'EVALUATED', :now)
                """,
        {"sid": str(uuid.uuid4()), "pid": b2b_pid, "org_b": org_b, "now": now},
    )

    # Valid snapshot with matching org_a
    conn.execute(
        sa.text(
            """
            INSERT INTO risk_audit_snapshots (
                id, portfolio_id, organization_id, compliance_status, total_rules_evaluated,
                critical_alerts_count, report_payload, notification_status, created_at
            )
            VALUES (:sid, :pid, :org_a, 'PASS', 1, 0, '{}', 'EVALUATED', :now)
            """
        ),
        {"sid": str(uuid.uuid4()), "pid": b2b_pid, "org_a": org_a, "now": now},
    )
    conn.commit()

    # 6. RESTRICT: user with memberships (even REMOVED) cannot be deleted
    conn.execute(
        sa.text("UPDATE org_memberships SET status = 'REMOVED' WHERE id = :id"),
        {"id": m_admin},
    )
    conn.commit()
    _assert_rejected(
        conn,
        "fk_org_memberships_user_id_users",
        "DELETE FROM users WHERE id = :uid",
        {"uid": u_admin},
    )

    # 7. RESTRICT: advisor referenced by client cannot be physically deleted
    _assert_rejected(
        conn,
        "fk_org_memberships_org_advisor",
        "DELETE FROM org_memberships WHERE id = :id",
        {"id": m_adv_a},
    )

    # 8. Every remaining "Yes" of section 3 and each UNIQUE
    _assert_rejected(
        conn,
        "uq_organizations_slug",
        "INSERT INTO organizations (id, name, slug, is_active, created_at, updated_at) "
        "SELECT :id, name, slug, is_active, created_at, updated_at FROM organizations WHERE id = :org",
        {"id": str(uuid.uuid4()), "org": org_a},
    )
    _assert_rejected(
        conn,
        "uq_org_memberships_org_user",
        "INSERT INTO org_memberships (id, organization_id, user_id, org_role, status, created_at, updated_at) "
        "VALUES (:id, :org, :uid, 'AUDITOR', 'ACTIVE', :now, :now)",
        {"id": str(uuid.uuid4()), "org": org_a, "uid": u_client, "now": now},
    )
    _assert_rejected(
        conn,
        "fk_portfolios_org_user_membership",
        "DELETE FROM org_memberships WHERE id = :id",
        {"id": m_client},
    )
    _assert_rejected(
        conn,
        "fk_org_memberships_organization_id_organizations",
        "DELETE FROM organizations WHERE id = :org",
        {"org": org_b},
    )
    # A member who also holds a portfolio: RESTRICT aborts the cascade as a whole
    _assert_rejected(
        conn,
        "fk_org_memberships_user_id_users",
        "DELETE FROM users WHERE id = :uid",
        {"uid": u_client},
    )
    count_portfolio = sa.text("SELECT COUNT(*) FROM portfolios WHERE id = :pid")
    count_snapshots = sa.text("SELECT COUNT(*) FROM risk_audit_snapshots WHERE portfolio_id = :pid")
    assert conn.execute(count_portfolio, {"pid": b2b_pid}).scalar_one() == 1
    assert conn.execute(count_snapshots, {"pid": b2b_pid}).scalar_one() == 1

    # Deleting the B2B portfolio cascades to its snapshots (rolled back afterwards)
    conn.execute(sa.text("DELETE FROM portfolios WHERE id = :pid"), {"pid": b2b_pid})
    assert conn.execute(count_snapshots, {"pid": b2b_pid}).scalar_one() == 0
    conn.rollback()

    # The inviter is not a member, so it can be deleted and invited_by_user_id becomes NULL
    conn.execute(
        sa.text("UPDATE org_memberships SET invited_by_user_id = :uid WHERE id = :id"),
        {"uid": u_outsider, "id": m_client},
    )
    conn.commit()

    # 9. Retail user without memberships still deletes with CASCADE on portfolios
    retail_pid = str(uuid.uuid4())
    conn.execute(
        sa.text(
            """
            INSERT INTO portfolios (id, user_id, organization_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
            VALUES (:pid, :uid, NULL, 'Retail Cascade', 'MODERATE', 0, 0, :now)
            """
        ),
        {"pid": retail_pid, "uid": u_outsider, "now": now},
    )
    conn.commit()
    conn.execute(sa.text("DELETE FROM users WHERE id = :uid"), {"uid": u_outsider})
    conn.commit()
    remaining = conn.execute(
        sa.text("SELECT COUNT(*) FROM portfolios WHERE id = :pid"), {"pid": retail_pid}
    ).scalar_one()
    assert remaining == 0
    invited_by = conn.execute(
        sa.text("SELECT invited_by_user_id FROM org_memberships WHERE id = :id"), {"id": m_client}
    ).scalar_one()
    assert invited_by is None
    conn.commit()


# ---------------------------------------------------------------------------
# Step 1: SQLite FK guard in env.py
# ---------------------------------------------------------------------------


def test_sqlite_injected_connection_with_foreign_keys_on_preserves_child_rows(
    tmp_path: Path,
) -> None:
    """Reproduces child-row wipe on batch_alter_table when PRAGMA foreign_keys=ON."""
    db_path = tmp_path / "fk_on_preserve.db"
    cfg = _sqlite_alembic_cfg(db_path)
    command.upgrade(cfg, REV_001)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            _seed_001_rows(conn)
            assert _row_counts(conn) == (2, 2, 1, 1)

            conn.execute(sa.text("PRAGMA foreign_keys=ON"))
            conn.commit()
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()
            assert not conn.in_transaction()

            cfg_injected = _sqlite_alembic_cfg(db_path)
            cfg_injected.attributes["connection"] = conn
            command.upgrade(cfg_injected, REV_002)

            assert _row_counts(conn) == (2, 2, 1, 1)
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()
    finally:
        engine.dispose()


def test_sqlite_migration_aborts_if_connection_has_open_transaction(tmp_path: Path) -> None:
    """do_run_migrations must fail fast on SQLite if the caller holds an open transaction."""
    db_path = tmp_path / "fk_open_tx.db"
    cfg = _sqlite_alembic_cfg(db_path)
    command.upgrade(cfg, REV_001)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
            assert conn.in_transaction()

            cfg_injected = _sqlite_alembic_cfg(db_path)
            cfg_injected.attributes["connection"] = conn
            with pytest.raises(RuntimeError, match="transaction"):
                command.upgrade(cfg_injected, REV_002)
    finally:
        engine.dispose()


def _insert_orphan_portfolio(conn: sa.Connection, portfolio_id: str) -> None:
    """Insert a portfolio without owner; possible because the app runs with foreign_keys=OFF."""
    conn.execute(
        sa.text(
            """
            INSERT INTO portfolios (id, user_id, name, investor_profile, cash_balance_ars, cash_balance_usd, updated_at)
            VALUES (:pid, 'missing-user', 'Orphan', 'MODERATE', 0, 0, :now)
            """
        ),
        {"pid": portfolio_id, "now": datetime.now(UTC)},
    )


def _seed_orphan_with_rowid_gap(db_path: Path) -> None:
    """Leave one orphan whose implicit rowid changes when batch_alter_table rebuilds the table."""
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            _insert_orphan_portfolio(conn, "deleted-first")
            _insert_orphan_portfolio(conn, "old-orphan")
            conn.execute(sa.text("DELETE FROM portfolios WHERE id = 'deleted-first'"))
    finally:
        engine.dispose()


def test_sqlite_preexisting_orphans_warn_but_do_not_block(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Orphans older than the run are reported on every command and never block it."""
    db_path = tmp_path / "fk_old_orphans.db"
    cfg = _sqlite_alembic_cfg(db_path)
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, REV_001)
    _seed_orphan_with_rowid_gap(db_path)

    for run in (
        lambda: command.upgrade(cfg, "head"),
        lambda: command.upgrade(cfg, "head"),
        lambda: command.check(cfg),
        lambda: command.current(cfg),
        lambda: command.stamp(cfg, "head"),
        lambda: command.downgrade(cfg, REV_002),
    ):
        caplog.clear()
        run()
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any("old-orphan" in message for message in warnings), warnings


async def test_init_db_starts_with_preexisting_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every application start succeeds on a local database that already holds orphan rows."""
    from app.core import database
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "fk_startup.db"
    await asyncio.to_thread(command.upgrade, _sqlite_alembic_cfg(db_path), REV_002)
    _seed_orphan_with_rowid_gap(db_path)

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.setattr(database, "_db_initialized", False)
    try:
        await database.init_db()
        await database.init_db()
    finally:
        await engine.dispose()


def test_sqlite_migration_fails_on_violations_it_introduces(tmp_path: Path) -> None:
    """A revision that creates an orphan fails, and the error names only the new row."""
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "test_orphan.py").write_text(
        "from alembic import op\n"
        "revision = 'test_orphan'\n"
        "down_revision = '003_b2b_organizations'\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "def upgrade():\n"
        '    op.execute("INSERT INTO portfolios (id, user_id, name, investor_profile, "\n'
        '               "cash_balance_ars, cash_balance_usd, updated_at) VALUES "\n'
        "               \"('new-orphan', 'missing-user', 'New', 'MODERATE', 0, 0, '2026-01-01')\")\n"
        "def downgrade():\n"
        "    pass\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "fk_new_orphans.db"
    command.upgrade(_sqlite_alembic_cfg(db_path), REV_001)
    _seed_orphan_with_rowid_gap(db_path)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("PRAGMA foreign_keys=ON"))
            conn.commit()

            cfg = _sqlite_alembic_cfg(db_path)
            cfg.set_main_option("path_separator", "os")
            cfg.set_main_option("version_path_separator", "os")
            cfg.set_main_option(
                "version_locations",
                os.pathsep.join([str(_BACKEND_DIR / "alembic" / "versions"), str(versions)]),
            )
            cfg.attributes["connection"] = conn
            with pytest.raises(RuntimeError, match="foreign_key_check") as exc_info:
                command.upgrade(cfg, "test_orphan")

            assert "new-orphan" in str(exc_info.value)
            assert "old-orphan" not in str(exc_info.value)
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Step 2: Migration 003 data conservation, constraints, downgrade, --sql
# ---------------------------------------------------------------------------


def test_migration_003_sqlite_roundtrip_and_fk_on_from_001(tmp_path: Path) -> None:
    """002 -> 003 -> 002 -> 003 preserves exact rows and decimals; 001 -> 003 with FK=ON too."""
    db_path = tmp_path / "roundtrip_003.db"
    cfg = _sqlite_alembic_cfg(db_path)
    command.upgrade(cfg, REV_002)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            _seed_002_exact_rows(conn)
            before = _snapshot_values(conn)
            assert before["counts"] == (2, 2, 1, 1)

            conn.execute(sa.text("PRAGMA foreign_keys=ON"))
            conn.commit()

            cfg_inj = _sqlite_alembic_cfg(db_path)
            cfg_inj.attributes["connection"] = conn

            command.upgrade(cfg_inj, REV_003)
            assert _snapshot_values(conn) == before
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()

            # alembic check compares the models with the latest revision only.
            command.upgrade(cfg_inj, "head")
            command.check(cfg_inj)
            assert _snapshot_values(conn) == before
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()

            command.downgrade(cfg_inj, REV_002)
            assert _snapshot_values(conn) == before
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()

            command.upgrade(cfg_inj, REV_003)
            assert _snapshot_values(conn) == before
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()
    finally:
        engine.dispose()

    # Also test 001 -> 003 directly with injected FK=ON connection
    db_path2 = tmp_path / "from_001_fk_on.db"
    cfg2 = _sqlite_alembic_cfg(db_path2)
    command.upgrade(cfg2, REV_001)
    engine2 = sa.create_engine(f"sqlite:///{db_path2.as_posix()}")
    try:
        with engine2.connect() as conn:
            _seed_001_rows(conn)
            conn.execute(sa.text("PRAGMA foreign_keys=ON"))
            conn.commit()

            cfg_inj2 = _sqlite_alembic_cfg(db_path2)
            cfg_inj2.attributes["connection"] = conn
            command.upgrade(cfg_inj2, REV_003)

            assert _row_counts(conn) == (2, 2, 1, 1)
            assert conn.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 1
            conn.commit()
    finally:
        engine2.dispose()


def test_migration_003_sqlite_constraints_and_downgrade_guard(tmp_path: Path) -> None:
    """Verify all DB constraints (FK + CHECK + RESTRICT) and downgrade abort on org data."""
    db_path = tmp_path / "constraints_003.db"
    cfg = _sqlite_alembic_cfg(db_path)
    command.upgrade(cfg, REV_003)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("PRAGMA foreign_keys=ON"))
            conn.commit()
            _assert_schema_matches_spec(conn)
            _exercise_b2b_constraints(conn)

            # Downgrade must fail when org data exists, leaving schema & version untouched
            with pytest.raises(RuntimeError, match="organizations=2"):
                command.downgrade(cfg, REV_002)

            ver = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            assert ver == REV_003
            tables = set(sa.inspect(conn).get_table_names())
            assert {"organizations", "org_memberships"} <= tables
            conn.commit()
    finally:
        engine.dispose()

    # Empty org tables allow clean downgrade to 002 and to base
    db_clean = tmp_path / "downgrade_clean.db"
    cfg_clean = _sqlite_alembic_cfg(db_clean)
    command.upgrade(cfg_clean, REV_003)
    command.downgrade(cfg_clean, REV_002)
    command.downgrade(cfg_clean, "base")
    with sqlite3.connect(db_clean) as raw_conn:
        remaining = {
            r[0]
            for r in raw_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert remaining <= {"alembic_version"}


# One row in a single table, so each of the four counts is checked on its own. Foreign keys are off.
_SINGLE_ORG_ROWS: dict[str, str] = {
    "organizations": (
        "INSERT INTO organizations (id, name, slug, created_at, updated_at) "
        "VALUES ('x', 'X', 'x', '2026-01-01', '2026-01-01')"
    ),
    "org_memberships": (
        "INSERT INTO org_memberships "
        "(id, organization_id, user_id, org_role, status, created_at, updated_at) "
        "VALUES ('x', 'x', 'x', 'CLIENT', 'REMOVED', '2026-01-01', '2026-01-01')"
    ),
    "portfolios": (
        "INSERT INTO portfolios (id, user_id, organization_id, name, investor_profile, "
        "cash_balance_ars, cash_balance_usd, updated_at) "
        "VALUES ('x', 'x', 'x', 'X', 'MODERATE', 0, 0, '2026-01-01')"
    ),
    "risk_audit_snapshots": (
        "INSERT INTO risk_audit_snapshots (id, portfolio_id, organization_id, compliance_status, "
        "total_rules_evaluated, critical_alerts_count, report_payload, notification_status, "
        "created_at) VALUES ('x', 'x', 'x', 'PASS', 1, 0, '{}', 'EVALUATED', '2026-01-01')"
    ),
}


def _expected_counts(table: str) -> str:
    return re.escape(
        "(" + ", ".join(f"{name}={int(name == table)}" for name in _SINGLE_ORG_ROWS) + ")"
    )


@pytest.mark.parametrize("table", list(_SINGLE_ORG_ROWS))
def test_migration_003_sqlite_downgrade_refuses_each_count(tmp_path: Path, table: str) -> None:
    db_path = tmp_path / "single_count.db"
    cfg = _sqlite_alembic_cfg(db_path)
    command.upgrade(cfg, REV_003)
    schema = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    with contextlib.closing(sqlite3.connect(db_path)) as raw:
        raw.execute(_SINGLE_ORG_ROWS[table])
        raw.commit()
        before = raw.execute(schema).fetchall()

    with pytest.raises(RuntimeError, match=_expected_counts(table)):
        command.downgrade(cfg, REV_002)

    with contextlib.closing(sqlite3.connect(db_path)) as raw:
        assert raw.execute(schema).fetchall() == before
        assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [(REV_003,)]


@pytest.mark.postgres_only
def test_migration_003_postgresql_downgrade_refuses_each_count_online_and_offline() -> None:
    """The online guard and the emitted DO block both refuse, and the script runs when clean."""
    with _disposable_pg_test_db() as (cfg, _async_url, sync_url, dsn):
        command.upgrade(cfg, REV_003)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            command.downgrade(cfg, f"{REV_003}:{REV_002}", sql=True)

        async def _run_script() -> None:
            conn = await asyncpg.connect(dsn)
            try:
                await conn.execute(out.getvalue())
            finally:
                await conn.close()

        engine = sa.create_engine(sync_url)
        try:
            for table, insert in _SINGLE_ORG_ROWS.items():
                with engine.begin() as conn:
                    # Skips foreign key triggers so a single table can hold the only row.
                    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
                    conn.execute(sa.text(insert))
                with pytest.raises(RuntimeError, match=_expected_counts(table)):
                    command.downgrade(cfg, REV_002)
                with pytest.raises(asyncpg.RaiseError, match=_expected_counts(table)):
                    asyncio.run(_run_script())
                with engine.connect() as conn:
                    _assert_schema_matches_spec(conn)
                with engine.begin() as conn:
                    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
                    conn.execute(sa.delete(sa.table(table)))

            asyncio.run(_run_script())
            with engine.connect() as conn:
                version = conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                assert version.scalar_one() == REV_002
                assert "organizations" not in sa.inspect(conn).get_table_names()
        finally:
            engine.dispose()


def test_migration_003_offline_sql_postgresql_and_sqlite_rejection() -> None:
    """Offline --sql on PG emits lock_timeout + DO $$ guard; SQLite --sql downgrade aborts."""
    pg_cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    pg_cfg.set_main_option(
        "sqlalchemy.url",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/investai_test",
    )

    out_up = io.StringIO()
    with contextlib.redirect_stdout(out_up):
        command.upgrade(pg_cfg, f"{REV_002}:{REV_003}", sql=True)
    up_sql = out_up.getvalue()
    assert "SET LOCAL lock_timeout = '5s'" in up_sql
    assert "CREATE TABLE organizations" in up_sql
    assert "CREATE TABLE org_memberships" in up_sql
    assert "RESET lock_timeout" in up_sql

    out_down = io.StringIO()
    with contextlib.redirect_stdout(out_down):
        command.downgrade(pg_cfg, f"{REV_003}:{REV_002}", sql=True)
    down_sql = out_down.getvalue()
    assert (
        "LOCK TABLE organizations, org_memberships, portfolios, risk_audit_snapshots IN SHARE ROW EXCLUSIVE MODE"
        in down_sql
    )
    assert "DO $$" in down_sql
    assert "RAISE EXCEPTION" in down_sql
    assert "RESET lock_timeout" in down_sql

    sqlite_cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    sqlite_cfg.set_main_option("sqlalchemy.url", "sqlite:///ignored_offline.db")
    with pytest.raises(RuntimeError, match="SQLite"):
        with contextlib.redirect_stdout(io.StringIO()):
            command.downgrade(sqlite_cfg, f"{REV_003}:{REV_002}", sql=True)


@contextlib.contextmanager
def _disposable_pg_test_db() -> Iterator[tuple[Config, str, str, str]]:
    """Create and drop an isolated PostgreSQL *_test database for migration DDL tests."""
    test_db_url = os.environ.get("TEST_DATABASE_URL", "")
    assert test_db_url, "TEST_DATABASE_URL must be set for postgres_only tests"
    parsed = make_url(test_db_url)
    temp_db = f"investai_m003_{uuid.uuid4().hex[:10]}_test"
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
            await conn.execute(f'DROP DATABASE IF EXISTS "{temp_db}"')
        finally:
            await conn.close()

    asyncio.run(_create())
    try:
        cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", async_url.replace("%", "%%"))
        yield cfg, async_url, sync_url, target_dsn
    finally:
        asyncio.run(_drop())


@pytest.mark.postgres_only
def test_migration_003_postgresql_roundtrip_constraints_and_downgrade_guard() -> None:
    """Full PostgreSQL 16 verification: 002->003->002->003, alembic check, constraints, downgrade guard."""
    with _disposable_pg_test_db() as (cfg, _async_url, sync_url, _dsn):
        command.upgrade(cfg, REV_002)

        engine = sa.create_engine(sync_url)
        try:
            with engine.connect() as conn:
                _seed_002_exact_rows(conn)
                before = _snapshot_values(conn)
                assert before["counts"] == (2, 2, 1, 1)

            command.upgrade(cfg, "head")
            command.check(cfg)
            command.downgrade(cfg, REV_003)

            with engine.connect() as conn:
                assert _snapshot_values(conn) == before

            command.downgrade(cfg, REV_002)
            with engine.connect() as conn:
                assert _snapshot_values(conn) == before

            command.upgrade(cfg, "head")
            command.check(cfg)
            command.downgrade(cfg, REV_003)

            with engine.connect() as conn:
                assert _snapshot_values(conn) == before
                _assert_schema_matches_spec(conn)
                _exercise_b2b_constraints(conn)

            with pytest.raises(RuntimeError, match="organizations=2"):
                command.downgrade(cfg, REV_002)

            with engine.connect() as conn:
                ver = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                assert ver == REV_003
        finally:
            engine.dispose()


@pytest.mark.postgres_only
def test_migration_003_postgresql_legacy_001_adoption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unversioned legacy 001 PostgreSQL database is adopted cleanly to head without drift error."""
    from app.core import database
    from app.core.config import settings
    from sqlalchemy.ext.asyncio import create_async_engine

    with _disposable_pg_test_db() as (cfg, async_url, _sync_url, target_dsn):
        command.upgrade(cfg, REV_001)

        async def _drop_version() -> None:
            conn = await asyncpg.connect(target_dsn)
            try:
                await conn.execute("DROP TABLE IF EXISTS alembic_version")
            finally:
                await conn.close()

        asyncio.run(_drop_version())

        async def _adopt_and_verify() -> None:
            engine = create_async_engine(async_url)
            monkeypatch.setattr(settings, "DATABASE_URL", async_url)
            monkeypatch.setattr(database, "async_engine", engine)
            monkeypatch.setattr(database, "_db_initialized", False)
            try:
                await database.init_db()
                conn = await asyncpg.connect(target_dsn)
                try:
                    ver = await conn.fetchval("SELECT version_num FROM alembic_version")
                    assert ver == HEAD_REVISION
                finally:
                    await conn.close()
            finally:
                await engine.dispose()

        asyncio.run(_adopt_and_verify())
        command.check(cfg)
