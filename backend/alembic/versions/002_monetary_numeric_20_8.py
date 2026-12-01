"""002_monetary_numeric_20_8

Revision ID: 002_monetary_numeric_20_8
Revises: 001_initial_schema
Create Date: 2026-12-01 14:35:00.000000

Migrates the 10 accounting columns (portfolios, holdings, rebalance_orders, assets.cedear_ratio)
from Float to Numeric(20, 8), adds rebalance_orders.currency with USD backfill, and supports
reversible downgrade().

Safety (PostgreSQL): the four tables are locked SHARE ROW EXCLUSIVE before the pre-flight, so no
write can slip in before the ALTERs; the pre-flight reports every invalid row and also refuses
non-zero values that would round to 0; ``lock_timeout`` is restored at the end of the revision.
Offline ``--sql`` emits the pre-flight as a PL/pgSQL ``DO`` block and the currency backfill as SQL.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "002_monetary_numeric_20_8"
down_revision: str | None = "001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Self-contained copy of USD-native tickers (migrations must not import app domain code).
# tests/unit/test_migration_002_contracts.py keeps it equal to order_settlement.USD_NATIVE_TICKERS.
_USD_NATIVE_TICKERS: tuple[str, ...] = ("AL30D", "GD30D", "AE38D", "AL35D", "GD35", "GD35D")

_MAX_ABS: float = 1_000_000_000_000.0  # 10^12
_MIN_NONZERO_ABS: float = 5e-9  # below this, ::numeric(20, 8) silently rounds a value to 0
_MAX_REPORTED: int = 20  # violations listed in the abort message (the total is always shown)

_LOCK_TIMEOUT: str = "5s"
# Fixed alphabetical order so concurrent migrations/tools cannot deadlock on these locks.
_LOCKED_TABLES: tuple[str, ...] = ("assets", "holdings", "portfolios", "rebalance_orders")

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


def _violation_condition(col: str, check_non_neg: bool) -> str:
    """
    SQL predicate (PostgreSQL and SQLite) matching values the conversion cannot keep exactly.

    ``ABS(NaN/Infinity) >= 1e12`` is true on PostgreSQL (NaN sorts above every number), so the
    first rule also covers non-finite values; SQLite cannot store them.
    """
    rules = [
        f"ABS({col}) >= 1e12",
        f"({col} <> 0 AND ABS({col}) < 5e-9)",
    ]
    if check_non_neg:
        rules.append(f"{col} < 0")
    return f"{col} IS NOT NULL AND ({' OR '.join(rules)})"


def _describe_violation(raw: object, check_non_neg: bool) -> str:
    value = float(raw)  # type: ignore[arg-type]
    if not math.isfinite(value):
        return f"non-finite value {value!r}"
    if abs(value) >= _MAX_ABS:
        return f"value {value} >= 10^12"
    if check_non_neg and value < 0.0:
        return f"negative value {value}"
    return f"nonzero value {value!r} would silently round to 0 (|v| < {_MIN_NONZERO_ABS})"


def _run_preflight(conn: sa.Connection) -> None:
    """Abort before any ALTER, reporting every invalid row (not only the first one)."""
    problems: list[str] = []
    for table, pk_col, col, check_non_neg in _PREFLIGHT_TARGETS:
        rows = conn.execute(
            sa.text(
                f"SELECT {pk_col}, {col} FROM {table} "
                f"WHERE {_violation_condition(col, check_non_neg)} ORDER BY {pk_col}"
            )
        ).fetchall()
        problems.extend(
            f"{table}.{col} (id={row_id}): {_describe_violation(raw, check_non_neg)}"
            for row_id, raw in rows
        )
    if problems:
        shown = "\n  - ".join(problems[:_MAX_REPORTED])
        extra = (
            f"\n  ... and {len(problems) - _MAX_REPORTED} more"
            if len(problems) > _MAX_REPORTED
            else ""
        )
        raise RuntimeError(
            f"Preflight abort: {len(problems)} value(s) cannot be stored exactly as "
            f"Numeric(20, 8); fix them and retry:\n  - {shown}{extra}"
        )


def _preflight_do_block() -> str:
    """
    The same checks as ``_run_preflight`` as one PL/pgSQL block, so offline ``--sql`` scripts
    (which cannot query the database while being generated) still validate when they run.
    """
    lines = ["DO $$", "DECLARE", "    n bigint;", "    problems text := '';", "BEGIN"]
    for table, _pk_col, col, check_non_neg in _PREFLIGHT_TARGETS:
        lines += [
            f"    SELECT count(*) INTO n FROM {table} "
            f"WHERE {_violation_condition(col, check_non_neg)};",
            "    IF n > 0 THEN",
            f"        problems := problems || format('%s row(s) in {table}.{col}; ', n);",
            "    END IF;",
        ]
    lines += [
        "    IF problems <> '' THEN",
        "        RAISE EXCEPTION 'Preflight abort: values that cannot be stored exactly as "
        "Numeric(20, 8) (non-finite, >= 10^12, negative, or rounding to zero): %', problems;",
        "    END IF;",
        "END",
        "$$;",
    ]
    return "\n".join(lines)


def _begin_pg_guard(conn: sa.Connection | None, *, lock_tables: bool) -> str | None:
    """
    Arm ``lock_timeout`` (transaction-local) and, for the upgrade, block concurrent writers.

    SHARE ROW EXCLUSIVE conflicts with every write but not with reads, and is held until the
    migration transaction ends, so no row can change between the pre-flight and the ALTERs.
    Returns the previous ``lock_timeout`` (online only) so it can be restored.
    """
    previous = (
        conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar_one()
        if conn is not None
        else None
    )
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    if lock_tables:
        op.execute(f"LOCK TABLE {', '.join(_LOCKED_TABLES)} IN SHARE ROW EXCLUSIVE MODE")
    return previous


def _end_pg_guard(conn: sa.Connection | None, previous: str | None) -> None:
    """
    Undo ``SET LOCAL lock_timeout``: alembic runs all pending revisions in ONE transaction, so
    the setting would otherwise leak into every later migration of the same run.
    """
    if conn is not None and previous is not None:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :v, true)"), {"v": previous})
    else:
        op.execute("RESET lock_timeout")  # offline script: no value to restore


def _connection_and_dialect() -> tuple[sa.Connection | None, bool]:
    is_offline = context.is_offline_mode()
    conn = None if is_offline else op.get_bind()
    dialect_name = context.get_context().dialect.name if is_offline else conn.dialect.name  # type: ignore[union-attr]
    if is_offline and dialect_name != "postgresql":
        raise RuntimeError(
            "Offline --sql mode for migration 002_monetary_numeric_20_8 supports PostgreSQL only."
        )
    return conn, dialect_name == "postgresql"


def upgrade() -> None:
    conn, is_pg = _connection_and_dialect()

    previous_lock_timeout: str | None = None
    if is_pg:
        # Lock BEFORE validating: otherwise a writer can commit a bad row between both steps.
        previous_lock_timeout = _begin_pg_guard(conn, lock_tables=True)

    if conn is not None:
        _run_preflight(conn)
    else:
        op.execute(_preflight_do_block())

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

    # 5. Backfill rebalance_orders.currency = 'USD' for USD-native tickers or USD assets.
    # Plain SQL, so the offline --sql script carries it too.
    tickers_sql = ", ".join(f"'{t}'" for t in _USD_NATIVE_TICKERS)
    op.execute(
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

    if is_pg:
        _end_pg_guard(conn, previous_lock_timeout)


def downgrade() -> None:
    conn, is_pg = _connection_and_dialect()

    previous_lock_timeout: str | None = None
    if is_pg:
        previous_lock_timeout = _begin_pg_guard(conn, lock_tables=False)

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

    if is_pg:
        _end_pg_guard(conn, previous_lock_timeout)
