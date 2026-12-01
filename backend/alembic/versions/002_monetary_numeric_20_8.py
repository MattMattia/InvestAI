"""002_monetary_numeric_20_8

Revision ID: 002_monetary_numeric_20_8
Revises: 001_initial_schema
Create Date: 2026-12-01 14:35:00.000000

Migrates the 10 accounting columns (portfolios, holdings, rebalance_orders, assets.cedear_ratio)
from Float to Numeric(20, 8) with pre-flight validation inside upgrade(), adds
rebalance_orders.currency with USD backfill, and supports reversible downgrade().
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import context, op

revision: str = "002_monetary_numeric_20_8"
down_revision: str | None = "001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Self-contained copy of USD-native tickers (migrations must not import app domain code).
_USD_NATIVE_TICKERS: tuple[str, ...] = ("AL30D", "GD30D", "AE38D", "AL35D", "GD35", "GD35D")

_MAX_ABS: float = 1_000_000_000_000.0  # 10^12
_MAX_ABS_DEC: Decimal = Decimal("1000000000000")

# (table_name, pk_col, column_name, check_non_negative)
_PREFLIGHT_TARGETS: tuple[tuple[str, str, str, bool], ...] = (
    ("portfolios", "id", "cash_balance_ars", True),
    ("portfolios", "id", "cash_balance_usd", True),
    ("holdings", "id", "quantity", True),
    ("holdings", "id", "average_buy_price", True),
    ("holdings", "id", "current_price", True),
    ("rebalance_orders", "id", "current_weight", False),
    ("rebalance_orders", "id", "target_weight", False),
    ("rebalance_orders", "id", "delta_amount", False),
    ("rebalance_orders", "id", "price_used", True),
    ("assets", "ticker", "cedear_ratio", False),
)


def _run_preflight(conn: sa.Connection) -> None:
    """Abort before any ALTER if any row contains non-finite, >= 10^12, or invalid negative values."""
    for table, pk_col, col, check_non_neg in _PREFLIGHT_TARGETS:
        rows = conn.execute(sa.text(f"SELECT {pk_col}, {col} FROM {table}")).fetchall()
        for row_id, raw in rows:
            if raw is None:
                continue
            if isinstance(raw, Decimal):
                if not raw.is_finite():
                    raise RuntimeError(
                        f"Preflight abort: non-finite value {raw!r} in {table}.{col} (id={row_id})"
                    )
                if abs(raw) >= _MAX_ABS_DEC:
                    raise RuntimeError(
                        f"Preflight abort: value {raw} >= 10^12 in {table}.{col} (id={row_id})"
                    )
                if check_non_neg and raw < Decimal("0"):
                    raise RuntimeError(
                        f"Preflight abort: negative value {raw} in {table}.{col} (id={row_id})"
                    )
            else:
                fval = float(raw)
                if not math.isfinite(fval):
                    raise RuntimeError(
                        f"Preflight abort: non-finite value {fval!r} in {table}.{col} (id={row_id})"
                    )
                if abs(fval) >= _MAX_ABS:
                    raise RuntimeError(
                        f"Preflight abort: value {fval} >= 10^12 in {table}.{col} (id={row_id})"
                    )
                if check_non_neg and fval < 0.0:
                    raise RuntimeError(
                        f"Preflight abort: negative value {fval} in {table}.{col} (id={row_id})"
                    )


def upgrade() -> None:
    is_offline = context.is_offline_mode()
    conn = None if is_offline else op.get_bind()
    dialect_name = (
        context.get_context().dialect.name
        if is_offline
        else (conn.dialect.name if conn is not None else "")
    )
    if is_offline and dialect_name != "postgresql":
        raise RuntimeError(
            "Offline --sql mode for migration 002_monetary_numeric_20_8 supports PostgreSQL only."
        )
    is_pg = dialect_name == "postgresql"

    if conn is not None:
        _run_preflight(conn)

    if is_pg:
        op.execute("SET LOCAL lock_timeout = '5s'")

    # 1. portfolios: cash_balance_ars, cash_balance_usd
    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.alter_column(
            "cash_balance_ars",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            existing_server_default="0.0",
            server_default="0",
            postgresql_using="cash_balance_ars::numeric(20, 8)",
        )
        batch_op.alter_column(
            "cash_balance_usd",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            existing_server_default="0.0",
            server_default="0",
            postgresql_using="cash_balance_usd::numeric(20, 8)",
        )

    # 2. holdings: quantity, average_buy_price, current_price
    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.alter_column(
            "quantity",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            postgresql_using="quantity::numeric(20, 8)",
        )
        batch_op.alter_column(
            "average_buy_price",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            existing_server_default="0.0",
            server_default="0",
            postgresql_using="average_buy_price::numeric(20, 8)",
        )
        batch_op.alter_column(
            "current_price",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            existing_server_default="0.0",
            server_default="0",
            postgresql_using="current_price::numeric(20, 8)",
        )

    # 3. rebalance_orders: 4 numeric columns + currency column
    has_currency = False
    if conn is not None:
        inspector = sa.inspect(conn)
        has_currency = any(
            c["name"] == "currency" for c in inspector.get_columns("rebalance_orders")
        )

    with op.batch_alter_table("rebalance_orders", schema=None) as batch_op:
        batch_op.alter_column(
            "current_weight",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            postgresql_using="current_weight::numeric(20, 8)",
        )
        batch_op.alter_column(
            "target_weight",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            postgresql_using="target_weight::numeric(20, 8)",
        )
        batch_op.alter_column(
            "delta_amount",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            postgresql_using="delta_amount::numeric(20, 8)",
        )
        batch_op.alter_column(
            "price_used",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
            postgresql_using="price_used::numeric(20, 8)",
        )
        if not has_currency:
            batch_op.add_column(
                sa.Column("currency", sa.String(length=3), server_default="ARS", nullable=False)
            )

    # 4. assets: cedear_ratio
    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.alter_column(
            "cedear_ratio",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=True,
            postgresql_using="cedear_ratio::numeric(20, 8)",
        )

    # 5. Backfill rebalance_orders.currency = 'USD' for USD-native tickers or USD assets (online only)
    if conn is not None:
        tickers_sql = ", ".join(f"'{t}'" for t in _USD_NATIVE_TICKERS)
        conn.execute(
            sa.text(
                f"""
                UPDATE rebalance_orders
                SET currency = 'USD'
                WHERE UPPER(TRIM(ticker)) IN ({tickers_sql})
                   OR EXISTS (
                       SELECT 1 FROM assets
                       WHERE UPPER(TRIM(assets.ticker)) = UPPER(TRIM(rebalance_orders.ticker))
                         AND UPPER(TRIM(assets.currency)) = 'USD'
                   )
                """
            )
        )


def downgrade() -> None:
    is_offline = context.is_offline_mode()
    conn = None if is_offline else op.get_bind()
    dialect_name = (
        context.get_context().dialect.name
        if is_offline
        else (conn.dialect.name if conn is not None else "")
    )
    if is_offline and dialect_name != "postgresql":
        raise RuntimeError(
            "Offline --sql mode for migration 002_monetary_numeric_20_8 supports PostgreSQL only."
        )
    is_pg = dialect_name == "postgresql"

    if is_pg:
        op.execute("SET LOCAL lock_timeout = '5s'")

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.alter_column(
            "cedear_ratio",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=True,
            postgresql_using="cedear_ratio::double precision",
        )

    with op.batch_alter_table("rebalance_orders", schema=None) as batch_op:
        batch_op.drop_column("currency")
        batch_op.alter_column(
            "price_used",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="price_used::double precision",
        )
        batch_op.alter_column(
            "delta_amount",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="delta_amount::double precision",
        )
        batch_op.alter_column(
            "target_weight",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="target_weight::double precision",
        )
        batch_op.alter_column(
            "current_weight",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="current_weight::double precision",
        )

    with op.batch_alter_table("holdings", schema=None) as batch_op:
        batch_op.alter_column(
            "current_price",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            existing_server_default="0",
            server_default="0.0",
            postgresql_using="current_price::double precision",
        )
        batch_op.alter_column(
            "average_buy_price",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            existing_server_default="0",
            server_default="0.0",
            postgresql_using="average_buy_price::double precision",
        )
        batch_op.alter_column(
            "quantity",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            postgresql_using="quantity::double precision",
        )

    with op.batch_alter_table("portfolios", schema=None) as batch_op:
        batch_op.alter_column(
            "cash_balance_usd",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            existing_server_default="0",
            server_default="0.0",
            postgresql_using="cash_balance_usd::double precision",
        )
        batch_op.alter_column(
            "cash_balance_ars",
            existing_type=sa.Numeric(precision=20, scale=8),
            type_=sa.Float(),
            existing_nullable=False,
            existing_server_default="0",
            server_default="0.0",
            postgresql_using="cash_balance_ars::double precision",
        )
