"""003_b2b_organizations

Revision ID: 003_b2b_organizations
Revises: 002_monetary_numeric_20_8
Create Date: 2026-12-21 19:20:00.000000

Adds B2B multi-tenant tables (organizations, org_memberships) and nullable organization_id
with composite FKs and indexes on portfolios and risk_audit_snapshots (L-36, T-6.1.2).
No monetary Numeric(20, 8) columns are altered.

Safety:
- PostgreSQL upgrade/downgrade guard lock_timeout = '5s' and restore previous value on exit.
- downgrade() refuses to run if any organization data exists (online or offline --sql DO $$),
  locking the four tables in SHARE ROW EXCLUSIVE MODE on PostgreSQL first.
- Offline --sql downgrade is rejected on SQLite because data-loss guards cannot be emitted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "003_b2b_organizations"
down_revision: str | None = "002_monetary_numeric_20_8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT: str = "5s"
_DOWNGRADE_LOCKED_TABLES: tuple[str, ...] = (
    "organizations",
    "org_memberships",
    "portfolios",
    "risk_audit_snapshots",
)


def _connection_and_dialect() -> tuple[sa.Connection | None, bool, str]:
    """Return (bind or None in offline --sql mode, is_postgresql, dialect_name)."""
    if context.is_offline_mode():
        dialect_name = context.get_context().dialect.name
        return None, dialect_name == "postgresql", dialect_name
    conn = op.get_bind()
    dialect_name = conn.dialect.name
    return conn, dialect_name == "postgresql", dialect_name


def _begin_pg_guard(conn: sa.Connection | None, *, lock_tables: bool) -> str | None:
    previous = (
        conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar_one()
        if conn is not None
        else None
    )
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    if lock_tables:
        op.execute(
            f"LOCK TABLE {', '.join(_DOWNGRADE_LOCKED_TABLES)} IN SHARE ROW EXCLUSIVE MODE"
        )
    return previous


def _end_pg_guard(conn: sa.Connection | None, previous: str | None) -> None:
    if conn is not None and previous is not None:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :v, true)"), {"v": previous})
    else:
        op.execute("RESET lock_timeout")


def _downgrade_guard_do_block() -> str:
    return "\n".join(
        [
            "DO $$",
            "DECLARE",
            "    n_orgs bigint;",
            "    n_memberships bigint;",
            "    n_portfolios bigint;",
            "    n_snapshots bigint;",
            "BEGIN",
            "    SELECT count(*) INTO n_orgs FROM organizations;",
            "    SELECT count(*) INTO n_memberships FROM org_memberships;",
            "    SELECT count(*) INTO n_portfolios FROM portfolios WHERE organization_id IS NOT NULL;",
            "    SELECT count(*) INTO n_snapshots FROM risk_audit_snapshots WHERE organization_id IS NOT NULL;",
            "    IF n_orgs > 0 OR n_memberships > 0 OR n_portfolios > 0 OR n_snapshots > 0 THEN",
            "        RAISE EXCEPTION 'Downgrade abort: organization data exists "
            "(organizations=%, org_memberships=%, portfolios=%, risk_audit_snapshots=%). "
            "Export or delete organization data explicitly before downgrading.', "
            "n_orgs, n_memberships, n_portfolios, n_snapshots;",
            "    END IF;",
            "END",
            "$$;",
        ]
    )


def _assert_no_organization_data(conn: sa.Connection) -> None:
    n_orgs = int(conn.execute(sa.text("SELECT COUNT(*) FROM organizations")).scalar_one())
    n_memberships = int(conn.execute(sa.text("SELECT COUNT(*) FROM org_memberships")).scalar_one())
    n_portfolios = int(
        conn.execute(
            sa.text("SELECT COUNT(*) FROM portfolios WHERE organization_id IS NOT NULL")
        ).scalar_one()
    )
    n_snapshots = int(
        conn.execute(
            sa.text("SELECT COUNT(*) FROM risk_audit_snapshots WHERE organization_id IS NOT NULL")
        ).scalar_one()
    )
    if any(count > 0 for count in (n_orgs, n_memberships, n_portfolios, n_snapshots)):
        raise RuntimeError(
            "Downgrade abort: organization data exists "
            f"(organizations={n_orgs}, org_memberships={n_memberships}, "
            f"portfolios={n_portfolios}, risk_audit_snapshots={n_snapshots}). "
            "Export or delete organization data explicitly before downgrading."
        )


def upgrade() -> None:
    conn, is_pg, _ = _connection_and_dialect()
    previous_lock_timeout: str | None = None
    if is_pg:
        previous_lock_timeout = _begin_pg_guard(conn, lock_tables=False)

    # 1. organizations
    op.create_table(
        "organizations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "risk_policy",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
        sa.UniqueConstraint("slug", name=op.f("uq_organizations_slug")),
    )

    # 2. org_memberships
    op.create_table(
        "org_memberships",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column(
            "org_role",
            sa.Enum(
                "ORG_ADMIN",
                "ADVISOR",
                "CLIENT",
                "AUDITOR",
                name="orgrole",
                native_enum=False,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "INVITED",
                "ACTIVE",
                "SUSPENDED",
                "REMOVED",
                name="membershipstatus",
                native_enum=False,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column("assigned_advisor_id", sa.String(length=36), nullable=True),
        sa.Column("invited_by_user_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_memberships")),
        sa.UniqueConstraint("organization_id", "user_id", name=op.f("uq_org_memberships_org_user")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_org_memberships_org_id")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_org_memberships_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_org_memberships_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by_user_id"],
            ["users.id"],
            name=op.f("fk_org_memberships_invited_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "assigned_advisor_id"],
            ["org_memberships.organization_id", "org_memberships.id"],
            name=op.f("fk_org_memberships_org_advisor"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "assigned_advisor_id IS NULL OR (org_role = 'CLIENT' AND assigned_advisor_id <> id)",
            name=op.f("ck_org_memberships_advisor_only_for_client"),
        ),
    )
    op.create_index(
        op.f("ix_org_memberships_user_status"),
        "org_memberships",
        ["user_id", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_org_memberships_org_role_status"),
        "org_memberships",
        ["organization_id", "org_role", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_org_memberships_org_advisor"),
        "org_memberships",
        ["organization_id", "assigned_advisor_id"],
        unique=False,
    )

    # 3. portfolios: nullable organization_id + composite unique, FKs and indexes
    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.add_column(sa.Column("organization_id", sa.String(length=36), nullable=True))
        batch_op.create_unique_constraint(op.f("uq_portfolios_org_id"), ["organization_id", "id"])
        batch_op.create_foreign_key(
            op.f("fk_portfolios_organization_id_organizations"),
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_foreign_key(
            op.f("fk_portfolios_org_user_membership"),
            "org_memberships",
            ["organization_id", "user_id"],
            ["organization_id", "user_id"],
            ondelete="RESTRICT",
        )
        batch_op.create_index(
            op.f("ix_portfolios_org_user"),
            ["organization_id", "user_id"],
            unique=False,
        )
        batch_op.create_index(
            op.f("ix_portfolios_org_updated_at"),
            ["organization_id", "updated_at"],
            unique=False,
        )

    # 4. risk_audit_snapshots: nullable organization_id + composite FK and index
    with op.batch_alter_table("risk_audit_snapshots", schema=None) as batch_op:
        batch_op.add_column(sa.Column("organization_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(
            op.f("fk_risk_audit_snapshots_organization_id_organizations"),
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_foreign_key(
            op.f("fk_risk_audit_snapshots_org_portfolio"),
            "portfolios",
            ["organization_id", "portfolio_id"],
            ["organization_id", "id"],
            ondelete="CASCADE",
        )
        batch_op.create_index(
            op.f("ix_risk_audit_snapshots_org_portfolio_created"),
            ["organization_id", "portfolio_id", "created_at"],
            unique=False,
        )

    if is_pg:
        _end_pg_guard(conn, previous_lock_timeout)


def downgrade() -> None:
    conn, is_pg, dialect_name = _connection_and_dialect()

    if conn is None and dialect_name == "sqlite":
        raise RuntimeError(
            "Offline --sql downgrade of 003_b2b_organizations is not supported on SQLite "
            "because the organization data guard cannot be emitted as executable SQL."
        )

    previous_lock_timeout: str | None = None
    if is_pg:
        previous_lock_timeout = _begin_pg_guard(conn, lock_tables=True)

    if conn is None:
        op.execute(_downgrade_guard_do_block())
    else:
        _assert_no_organization_data(conn)

    # 1. risk_audit_snapshots
    with op.batch_alter_table("risk_audit_snapshots", schema=None) as batch_op:
        batch_op.drop_index(op.f("ix_risk_audit_snapshots_org_portfolio_created"))
        batch_op.drop_constraint(op.f("fk_risk_audit_snapshots_org_portfolio"), type_="foreignkey")
        batch_op.drop_constraint(
            op.f("fk_risk_audit_snapshots_organization_id_organizations"), type_="foreignkey"
        )
        batch_op.drop_column("organization_id")

    # 2. portfolios
    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.drop_index(op.f("ix_portfolios_org_updated_at"))
        batch_op.drop_index(op.f("ix_portfolios_org_user"))
        batch_op.drop_constraint(op.f("fk_portfolios_org_user_membership"), type_="foreignkey")
        batch_op.drop_constraint(
            op.f("fk_portfolios_organization_id_organizations"), type_="foreignkey"
        )
        batch_op.drop_constraint(op.f("uq_portfolios_org_id"), type_="unique")
        batch_op.drop_column("organization_id")

    # 3. org_memberships
    op.drop_index(op.f("ix_org_memberships_org_advisor"), table_name="org_memberships")
    op.drop_index(op.f("ix_org_memberships_org_role_status"), table_name="org_memberships")
    op.drop_index(op.f("ix_org_memberships_user_status"), table_name="org_memberships")
    op.drop_table("org_memberships")

    # 4. organizations
    op.drop_table("organizations")

    if is_pg:
        _end_pg_guard(conn, previous_lock_timeout)
