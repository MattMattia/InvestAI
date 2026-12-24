"""005_order_type_and_price_unit

Revision ID: 005_order_type_and_price_unit
Revises: 004_cash_movements
Create Date: 2026-12-23 19:50:00.000000

Adds DDL columns for L-08b:
- rebalance_orders.order_type (NOT NULL, server_default 'MARKET', CHECK IN ('MARKET', 'LIMIT'))
- rebalance_orders.limit_price (Numeric(20, 8), nullable)
- assets.price_unit (Integer, NOT NULL, server_default '1', CHECK IN (1, 100))
- holdings.price_scale_unverified (Boolean, NOT NULL, server_default false)

Safety:
- PostgreSQL upgrade/downgrade guard lock_timeout = '5s' and restore previous value on exit.
- downgrade() aborts before dropping columns if any non-terminal LIMIT order exists
  (online and offline PostgreSQL DO $$). Offline SQLite downgrade is rejected.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "005_order_type_and_price_unit"
down_revision: str | None = "004_cash_movements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT: str = "5s"
_TERMINAL_STATUSES_SQL: str = "('EXECUTED', 'FILLED', 'CANCELLED', 'REJECTED', 'FAILED')"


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


def _downgrade_limit_guard_do_block() -> str:
    return "\n".join(
        [
            "DO $$",
            "DECLARE",
            "    n_limit bigint;",
            "BEGIN",
            "    SELECT count(*) INTO n_limit FROM rebalance_orders",
            f"    WHERE UPPER(order_type) = 'LIMIT' AND UPPER(status) NOT IN {_TERMINAL_STATUSES_SQL};",
            "    IF n_limit > 0 THEN",
            "        RAISE EXCEPTION 'Downgrade abort (005): % active LIMIT order(s) exist. "
            "Cancel active LIMIT orders before downgrading.', n_limit;",
            "    END IF;",
            "END",
            "$$;",
        ]
    )


def _assert_no_active_limit_orders(conn: sa.Connection) -> None:
    n_limit = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM rebalance_orders "
                f"WHERE UPPER(order_type) = 'LIMIT' AND UPPER(status) NOT IN {_TERMINAL_STATUSES_SQL}"
            )
        ).scalar_one()
    )
    if n_limit > 0:
        raise RuntimeError(
            f"Downgrade abort (005): {n_limit} active LIMIT order(s) exist. "
            "Cancel active LIMIT orders before downgrading."
        )


def upgrade() -> None:
    previous = _begin_pg_guard()

    with op.batch_alter_table("rebalance_orders", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "order_type",
                sa.String(length=10),
                server_default="MARKET",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column(
                "limit_price",
                sa.Numeric(20, 8),
                nullable=True,
            )
        )
        batch_op.create_check_constraint(
            op.f("ck_rebalance_orders_order_type_valid"),
            "order_type IN ('MARKET', 'LIMIT')",
        )

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "price_unit",
                sa.Integer(),
                server_default="1",
                nullable=False,
            )
        )
        batch_op.create_check_constraint(
            op.f("ck_assets_price_unit_valid"),
            "price_unit IN (1, 100)",
        )

    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "price_scale_unverified",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )

    _end_pg_guard(previous)


def downgrade() -> None:
    dialect_name = op.get_context().dialect.name
    if context.is_offline_mode() and dialect_name == "sqlite":
        raise RuntimeError(
            "Offline --sql downgrade of 005_order_type_and_price_unit is not supported on SQLite "
            "because the active LIMIT order guard cannot be emitted as executable SQL."
        )

    previous = _begin_pg_guard()

    if context.is_offline_mode():
        op.execute(_downgrade_limit_guard_do_block())
    else:
        _assert_no_active_limit_orders(op.get_bind())

    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.drop_column("price_scale_unverified")

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_assets_price_unit_valid"), type_="check")
        batch_op.drop_column("price_unit")

    with op.batch_alter_table("rebalance_orders", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_rebalance_orders_order_type_valid"), type_="check")
        batch_op.drop_column("limit_price")
        batch_op.drop_column("order_type")

    _end_pg_guard(previous)
