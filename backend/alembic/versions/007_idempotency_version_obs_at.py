"""007_idempotency_version_obs_at

Revision ID: 007_idempotency_version_obs_at
Revises: 006_normalize_asset_taxonomy
Create Date: 2026-12-26 16:00:00.000000

Adds DDL structures for L-08c (OBS-G1-08, OBS-G1-09):
- idempotency_records table for per-user request deduplication.
- holdings.version and portfolios.version (Integer, NOT NULL, server_default='1').
- holdings.price_observed_at and assets.price_observed_at (DateTime(timezone=True), nullable).

Safety:
- PostgreSQL upgrade/downgrade guard lock_timeout = '5s' and restore previous value on exit.
- Column changes use op.batch_alter_table for SQLite compatibility.
- downgrade() drops the four columns and the idempotency_records table; stored keys are lost.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "007_idempotency_version_obs_at"
down_revision: str | None = "006_normalize_asset_taxonomy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT: str = "5s"


def _begin_pg_guard() -> str | None:
    """Bound lock waits on PostgreSQL; return the previous value when running online."""
    if op.get_context().dialect.name != "postgresql":
        return None
    previous = None
    if not context.is_offline_mode():
        previous = (
            op.get_bind().execute(sa.text("SELECT current_setting('lock_timeout')")).scalar_one()
        )
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    return previous


def _end_pg_guard(previous: str | None) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    if previous is None:
        op.execute("RESET lock_timeout")
        return
    op.get_bind().execute(
        sa.text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous}
    )


def upgrade() -> None:
    previous = _begin_pg_guard()

    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=True),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("scope", sa.String(length=40), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_payload", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_idempotency_records")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_idempotency_records_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_idempotency_records_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_idempotency_records_user_key",
        ),
    )
    op.create_index(
        "ix_idempotency_records_org_user",
        "idempotency_records",
        ["organization_id", "user_id"],
        unique=False,
    )
    op.create_index(
        "ix_idempotency_records_created_at",
        "idempotency_records",
        ["created_at"],
        unique=False,
    )

    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("version", sa.Integer(), server_default="1", nullable=False)
        )
        batch_op.add_column(
            sa.Column("price_observed_at", sa.DateTime(timezone=True), nullable=True)
        )

    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("version", sa.Integer(), server_default="1", nullable=False)
        )

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("price_observed_at", sa.DateTime(timezone=True), nullable=True)
        )

    _end_pg_guard(previous)


def downgrade() -> None:
    previous = _begin_pg_guard()

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.drop_column("price_observed_at")

    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.drop_column("version")

    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.drop_column("price_observed_at")
        batch_op.drop_column("version")

    op.drop_index("ix_idempotency_records_created_at", table_name="idempotency_records")
    op.drop_index("ix_idempotency_records_org_user", table_name="idempotency_records")
    op.drop_table("idempotency_records")

    _end_pg_guard(previous)
