"""008_timescaledb_bars_assets

Revision ID: 008_timescaledb_bars_assets
Revises: 007_idempotency_version_obs_at
Create Date: 2026-12-26 18:45:00.000000

Schema and data migration for L-09 (T-2.1.4):
- Restructures market_bars with composite PK (ticker, timeframe, timestamp), ExactNumeric
  Numeric(20, 8) prices/vwap, session_type with CHECK constraint, and ascending composite
  index ix_market_bars_ticker_timestamp (ticker, timestamp).
- Enables TimescaleDB hypertable (7-day chunks, create_default_indexes => FALSE) and 30-day
  compression policy when TimescaleDB Community is preloaded and installable; degrades
  cleanly with a single WARNING otherwise.
- Adds assets.market_calendar with CHECK constraint and deterministic backfill.
- Corrects cedear_ratio and underlying_ticker for the 10 confirmed BYMA CEDEARs, and sets
  cedear_ratio = NULL on non-CEDEARs and unlisted CEDEARs carrying the invented ratio 20.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import context, op

logger = logging.getLogger("alembic.migration.008")

revision: str = "008_timescaledb_bars_assets"
down_revision: str | None = "007_idempotency_version_obs_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT: str = "5s"

_SESSION_TYPE_CHECK = (
    "session_type IN ('CORE', 'PRE_MARKET', 'POST_MARKET', 'OVERNIGHT', "
    "'CONTINUOUS_24X7', 'CLOSED')"
)
_MARKET_CALENDAR_CHECK = (
    "market_calendar IN ('BYMA_EQUITY', 'BYMA_FIXED_INCOME', 'US_EQUITIES_23X5', 'CRYPTO_24X7')"
)

# Frozen official BYMA CEDEAR ratios (2026-12-22 list, Spec 02 §2.1); zero app.* imports.
_CONFIRMED_CEDEARS: dict[str, tuple[str, str]] = {
    "AAPL": ("20", "AAPL"),
    "NVDA": ("24", "NVDA"),
    "MSFT": ("30", "MSFT"),
    "SPY": ("60", "SPY"),
    "QQQ": ("20", "QQQ"),
    "MELI": ("120", "MELI"),
    "KO": ("5", "KO"),
    "TSLA": ("15", "TSLA"),
    "AMZN": ("144", "AMZN"),
    "GOOGL": ("58", "GOOGL"),
}

_CONFIRMED_CEDEAR_LIST_SQL = "(" + ", ".join(f"'{t}'" for t in sorted(_CONFIRMED_CEDEARS)) + ")"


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


def _upgrade_market_bars_postgresql() -> None:
    op.drop_index("ix_market_bars_ticker", table_name="market_bars")
    op.drop_index("ix_market_bars_timestamp", table_name="market_bars")
    op.drop_constraint(op.f("pk_market_bars"), "market_bars", type_="primary")
    op.drop_constraint("uq_market_bar_ticker_tf_timestamp", "market_bars", type_="unique")
    op.drop_column("market_bars", "id")

    for col in ("open_price", "high_price", "low_price", "close_price"):
        op.alter_column(
            "market_bars",
            col,
            existing_type=sa.Numeric(precision=18, scale=4),
            type_=sa.Numeric(precision=20, scale=8),
            existing_nullable=False,
        )
    op.alter_column(
        "market_bars",
        "vwap",
        existing_type=sa.Numeric(precision=18, scale=4),
        type_=sa.Numeric(precision=20, scale=8),
        existing_nullable=True,
    )
    op.add_column(
        "market_bars",
        sa.Column("session_type", sa.String(length=20), server_default="CORE", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_market_bars_session_type_valid"),
        "market_bars",
        _SESSION_TYPE_CHECK,
    )
    op.create_primary_key(
        op.f("pk_market_bars"),
        "market_bars",
        ["ticker", "timeframe", "timestamp"],
    )
    op.create_index(
        "ix_market_bars_ticker_timestamp",
        "market_bars",
        ["ticker", "timestamp"],
        unique=False,
    )


def _upgrade_market_bars_sqlite() -> None:
    op.drop_index("ix_market_bars_ticker", table_name="market_bars")
    op.drop_index("ix_market_bars_timestamp", table_name="market_bars")

    op.create_table(
        "_market_bars_008",
        sa.Column("ticker", sa.String(length=30), nullable=False),
        sa.Column("timeframe", sa.String(length=10), server_default="1d", nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open_price", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("high_price", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("low_price", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("close_price", sa.Numeric(precision=20, scale=8), nullable=False),
        sa.Column("volume", sa.Numeric(precision=24, scale=4), server_default="0", nullable=False),
        sa.Column("vwap", sa.Numeric(precision=20, scale=8), nullable=True),
        sa.Column("session_type", sa.String(length=20), server_default="CORE", nullable=False),
        sa.CheckConstraint(_SESSION_TYPE_CHECK, name=op.f("ck_market_bars_session_type_valid")),
        sa.PrimaryKeyConstraint("ticker", "timeframe", "timestamp", name=op.f("pk_market_bars")),
    )
    op.execute(
        """
        INSERT INTO _market_bars_008 (
            ticker, timeframe, timestamp, open_price, high_price,
            low_price, close_price, volume, vwap, session_type
        )
        SELECT
            ticker, timeframe, timestamp, open_price, high_price,
            low_price, close_price, volume, vwap, 'CORE'
        FROM market_bars
        """
    )
    op.drop_table("market_bars")
    op.rename_table("_market_bars_008", "market_bars")
    op.create_index(
        "ix_market_bars_ticker_timestamp",
        "market_bars",
        ["ticker", "timestamp"],
        unique=False,
    )


def _enable_timescaledb_online(conn: sa.Connection) -> None:
    """Activate TimescaleDB hypertable and compression when available, else warn once."""
    ext_row = conn.execute(
        sa.text(
            "SELECT installed_version FROM pg_available_extensions WHERE name = 'timescaledb'"
        )
    ).first()
    if ext_row is None:
        logger.warning(
            "008_timescaledb_bars_assets: extension 'timescaledb' is not available on this "
            "PostgreSQL server; market_bars remains a regular table."
        )
        return

    # Safe for non-superusers (shared_preload_libraries requires superuser and aborts tx).
    preloaded = bool(
        conn.execute(
            sa.text("SELECT current_setting('timescaledb.max_background_workers', true) IS NOT NULL")
        ).scalar_one()
    )
    if not preloaded:
        logger.warning(
            "008_timescaledb_bars_assets: extension 'timescaledb' is not preloaded; "
            "market_bars remains a regular table."
        )
        return

    installed_version = ext_row[0]
    if installed_version is None:
        try:
            with conn.begin_nested():
                conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        except sa.exc.DBAPIError as exc:
            logger.warning(
                "008_timescaledb_bars_assets: could not enable extension 'timescaledb' (%s); "
                "market_bars remains a regular table.",
                type(exc.orig).__name__ if exc.orig is not None else type(exc).__name__,
            )
            return

    conn.execute(
        sa.text(
            "SELECT create_hypertable("
            "'market_bars', by_range('timestamp', INTERVAL '7 days'), "
            "create_default_indexes => FALSE, migrate_data => TRUE, if_not_exists => TRUE)"
        )
    )

    license_mode = conn.execute(
        sa.text("SELECT current_setting('timescaledb.license', true)")
    ).scalar_one()
    if license_mode == "timescale":
        conn.execute(
            sa.text(
                "ALTER TABLE market_bars SET ("
                "timescaledb.compress, "
                "timescaledb.compress_segmentby = 'ticker, timeframe', "
                "timescaledb.compress_orderby = 'timestamp DESC')"
            )
        )
        conn.execute(
            sa.text(
                "SELECT add_compression_policy("
                "'market_bars', compress_after => INTERVAL '30 days', if_not_exists => TRUE)"
            )
        )
    else:
        logger.warning(
            "008_timescaledb_bars_assets: timescaledb.license=%r does not support compression; "
            "skipping compression policy.",
            license_mode,
        )


def _backfill_assets(dialect_name: str) -> None:
    is_pg = dialect_name == "postgresql"

    # 1. Backfill market_calendar matching MultiCalendarSessionManager._match_resolution_rules
    op.execute(
        """
        UPDATE assets
        SET market_calendar = CASE
            WHEN UPPER(asset_type) IN ('CRYPTO', 'DEFI')
                 OR UPPER(market) IN ('CRYPTO', 'BINANCE', 'COINBASE', 'CEX', 'DEX')
                THEN 'CRYPTO_24X7'
            WHEN UPPER(asset_type) = 'CEDEAR'
                THEN 'BYMA_EQUITY'
            WHEN UPPER(asset_type) IN (
                     'BOND', 'BOND_SOVEREIGN', 'BOND_CORPORATE', 'TREASURY_BILL',
                     'FIXED_INCOME', 'ON', 'LECAP', 'BONCAP'
                 )
                 AND (market IS NULL OR UPPER(market) IN ('BYMA', 'BCBA', 'MERVAL', 'MAE'))
                THEN 'BYMA_FIXED_INCOME'
            WHEN UPPER(market) IN ('NYSE', 'NASDAQ', 'ARCA', 'NYSE_ARCA', 'AMEX', 'US')
                THEN 'US_EQUITIES_23X5'
            ELSE 'BYMA_EQUITY'
        END
        """
    )

    # 2. Correct ratios and underlying_ticker for the 10 confirmed BYMA CEDEARs
    if context.is_offline_mode():
        for ticker, (ratio_str, underlying) in _CONFIRMED_CEDEARS.items():
            op.execute(
                f"UPDATE assets SET cedear_ratio = {ratio_str}, underlying_ticker = '{underlying}' "
                f"WHERE UPPER(ticker) = '{ticker}' AND UPPER(asset_type) = 'CEDEAR'"
            )
    else:
        conn = op.get_bind()
        for ticker, (ratio_str, underlying) in _CONFIRMED_CEDEARS.items():
            ratio_param: Decimal | str = Decimal(ratio_str) if is_pg else ratio_str
            conn.execute(
                sa.text(
                    "UPDATE assets SET cedear_ratio = :ratio, underlying_ticker = :underlying "
                    "WHERE UPPER(ticker) = :ticker AND UPPER(asset_type) = 'CEDEAR'"
                ),
                {"ratio": ratio_param, "underlying": underlying, "ticker": ticker},
            )

    # 3. Null out cedear_ratio on non-CEDEARs and on unlisted CEDEARs with invented ratio 20
    op.execute(
        "UPDATE assets SET cedear_ratio = NULL "
        "WHERE UPPER(asset_type) != 'CEDEAR' AND cedear_ratio IS NOT NULL"
    )
    op.execute(
        "UPDATE assets SET cedear_ratio = NULL "
        f"WHERE UPPER(asset_type) = 'CEDEAR' "
        f"AND UPPER(ticker) NOT IN {_CONFIRMED_CEDEAR_LIST_SQL} "
        "AND cedear_ratio = 20"
    )


def upgrade() -> None:
    dialect_name = op.get_context().dialect.name
    previous = _begin_pg_guard()

    # 1. market_bars schema upgrade
    if dialect_name == "postgresql":
        _upgrade_market_bars_postgresql()
        if not context.is_offline_mode():
            _enable_timescaledb_online(op.get_bind())
    else:
        _upgrade_market_bars_sqlite()

    # 2. assets.market_calendar + ratio cleanup
    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "market_calendar",
                sa.String(length=30),
                server_default="BYMA_EQUITY",
                nullable=False,
            )
        )
        batch_op.create_check_constraint(
            op.f("ck_assets_market_calendar_valid"),
            _MARKET_CALENDAR_CHECK,
        )

    _backfill_assets(dialect_name)

    _end_pg_guard(previous)


def _downgrade_market_bars_postgresql() -> None:
    if not context.is_offline_mode():
        conn = op.get_bind()
        has_ts = (
            conn.execute(
                sa.text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).scalar_one_or_none()
            is not None
        )
        if has_ts:
            is_ht = (
                conn.execute(
                    sa.text(
                        "SELECT 1 FROM timescaledb_information.hypertables "
                        "WHERE hypertable_schema = current_schema() "
                        "AND hypertable_name = 'market_bars'"
                    )
                ).scalar_one_or_none()
                is not None
            )
            if is_ht:
                # Mandatory order to prevent deadlock with the background compression worker.
                conn.execute(
                    sa.text(
                        "SELECT remove_compression_policy('market_bars', if_exists => TRUE)"
                    )
                )

    op.execute("LOCK TABLE market_bars IN ACCESS EXCLUSIVE MODE")
    op.create_table(
        "_market_bars_001",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ticker", sa.String(length=30), nullable=False),
        sa.Column("timeframe", sa.String(length=10), server_default="1d", nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("high_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("low_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("close_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("volume", sa.Numeric(precision=24, scale=4), server_default="0", nullable=False),
        sa.Column("vwap", sa.Numeric(precision=18, scale=4), nullable=True),
    )
    op.execute(
        """
        INSERT INTO _market_bars_001 (
            id, ticker, timeframe, timestamp, open_price, high_price,
            low_price, close_price, volume, vwap
        )
        SELECT
            gen_random_uuid(),
            ticker,
            timeframe,
            timestamp,
            ROUND(open_price, 4)::numeric(18, 4),
            ROUND(high_price, 4)::numeric(18, 4),
            ROUND(low_price, 4)::numeric(18, 4),
            ROUND(close_price, 4)::numeric(18, 4),
            volume,
            CASE WHEN vwap IS NOT NULL THEN ROUND(vwap, 4)::numeric(18, 4) ELSE NULL END
        FROM market_bars
        """
    )
    op.drop_table("market_bars")
    op.rename_table("_market_bars_001", "market_bars")
    op.create_primary_key(op.f("pk_market_bars"), "market_bars", ["id"])
    op.create_unique_constraint(
        "uq_market_bar_ticker_tf_timestamp",
        "market_bars",
        ["ticker", "timeframe", "timestamp"],
    )
    op.create_index("ix_market_bars_ticker", "market_bars", ["ticker"], unique=False)
    op.create_index("ix_market_bars_timestamp", "market_bars", ["timestamp"], unique=False)


def _downgrade_market_bars_sqlite() -> None:
    op.drop_index("ix_market_bars_ticker_timestamp", table_name="market_bars")
    op.create_table(
        "_market_bars_001",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ticker", sa.String(length=30), nullable=False),
        sa.Column("timeframe", sa.String(length=10), server_default="1d", nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("high_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("low_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("close_price", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("volume", sa.Numeric(precision=24, scale=4), server_default="0", nullable=False),
        sa.Column("vwap", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_bars")),
        sa.UniqueConstraint(
            "ticker",
            "timeframe",
            "timestamp",
            name="uq_market_bar_ticker_tf_timestamp",
        ),
    )
    op.execute(
        """
        INSERT INTO _market_bars_001 (
            id, ticker, timeframe, timestamp, open_price, high_price,
            low_price, close_price, volume, vwap
        )
        SELECT
            lower(hex(randomblob(16))),
            ticker,
            timeframe,
            timestamp,
            ROUND(open_price, 4),
            ROUND(high_price, 4),
            ROUND(low_price, 4),
            ROUND(close_price, 4),
            volume,
            CASE WHEN vwap IS NOT NULL THEN ROUND(vwap, 4) ELSE NULL END
        FROM market_bars
        """
    )
    op.drop_table("market_bars")
    op.rename_table("_market_bars_001", "market_bars")
    op.create_index("ix_market_bars_ticker", "market_bars", ["ticker"], unique=False)
    op.create_index("ix_market_bars_timestamp", "market_bars", ["timestamp"], unique=False)


def downgrade() -> None:
    dialect_name = op.get_context().dialect.name
    previous = _begin_pg_guard()

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_assets_market_calendar_valid"), type_="check")
        batch_op.drop_column("market_calendar")

    if dialect_name == "postgresql":
        _downgrade_market_bars_postgresql()
    else:
        _downgrade_market_bars_sqlite()

    _end_pg_guard(previous)
