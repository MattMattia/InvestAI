"""004_cash_movements

Revision ID: 004_cash_movements
Revises: 003_b2b_organizations
Create Date: 2026-12-21 23:30:00.000000

Adds cash_movements: applied deposits and withdrawals with a per-portfolio idempotency key.

Safety:
- Only creates a table. On PostgreSQL its foreign key briefly locks portfolios against writes, so
  lock_timeout is bounded to 5s and the previous value is restored on exit.
- downgrade() drops the movement history and the retry protection; balances are not touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "004_cash_movements"
down_revision: str | None = "003_b2b_organizations"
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
        "cash_movements",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("portfolio_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("direction", sa.String(length=10), nullable=False),
        sa.Column("amount", sa.Numeric(20, 8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cash_movements")),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_cash_movements_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "portfolio_id",
            "idempotency_key",
            name=op.f("uq_cash_movements_portfolio_idempotency_key"),
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_cash_movements_amount_positive")),
    )
    _end_pg_guard(previous)


def downgrade() -> None:
    previous = _begin_pg_guard()
    op.drop_table("cash_movements")
    _end_pg_guard(previous)
