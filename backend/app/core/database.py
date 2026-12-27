import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, MetaData, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings

is_sqlite = settings.ASYNC_DATABASE_URI.startswith("sqlite")

engine_kwargs = {
    "echo": False,
    "future": True,
}

if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    engine_kwargs["pool_pre_ping"] = True
    engine_kwargs["pool_size"] = settings.DB_POOL_SIZE
    engine_kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW

# Configure asynchronous SQLAlchemy 2.0 Engine
async_engine = create_async_engine(
    settings.ASYNC_DATABASE_URI,
    **engine_kwargs,
)

# Async session factory
AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


POSTGRES_NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """
    Base Declarative class for all SQLAlchemy 2.0 ORM models in InvestAI.
    """

    metadata = MetaData(naming_convention=POSTGRES_NAMING_CONVENTION)


ALEMBIC_INI_PATH: Path = Path(__file__).resolve().parents[2] / "alembic.ini"
BASELINE_REVISION: str = "001_initial_schema"
# Tables and columns added by revisions after BASELINE_REVISION so unversioned 001 databases can
# still be adopted. Each new revision adding tables or columns must extend these sets.
LEGACY_POST_BASELINE_TABLES: frozenset[str] = frozenset(
    {"organizations", "org_memberships", "cash_movements", "idempotency_records"}
)
LEGACY_POST_BASELINE_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("rebalance_orders", "currency"),
        ("rebalance_orders", "order_type"),
        ("rebalance_orders", "limit_price"),
        ("assets", "price_unit"),
        ("assets", "price_observed_at"),
        ("assets", "market_calendar"),
        ("market_bars", "session_type"),
        ("holdings", "price_scale_unverified"),
        ("holdings", "version"),
        ("holdings", "price_observed_at"),
        ("portfolios", "organization_id"),
        ("portfolios", "version"),
        ("risk_audit_snapshots", "organization_id"),
    }
)
# Columns present in BASELINE_REVISION (001) that a later migration removed.
LEGACY_REMOVED_BASELINE_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("market_bars", "id"),
    }
)

# PostgreSQL advisory lock keys (L-04, D2). They must differ: stamp/upgrade open their own
# connection and take the migration lock while migrate_to_head still holds the adoption lock.
MIGRATION_LOCK_KEY: int = 0x496E766573740001
SCHEMA_ADOPTION_LOCK_KEY: int = 0x496E766573740002
# Serializes mark-to-market writes when several uvicorn workers run the market sync (L-04.1).
MARKET_PRICE_SYNC_LOCK_KEY: int = 0x496E766573740003

_db_initialized = False
_init_lock = asyncio.Lock()


class SchemaDriftError(RuntimeError):
    """Raised when an unversioned legacy database does not match the ORM schema."""


def build_alembic_config() -> Config:
    """Build the Alembic config from backend/alembic.ini, independent of the current cwd."""
    if not ALEMBIC_INI_PATH.is_file():
        raise RuntimeError(f"Alembic configuration not found at {ALEMBIC_INI_PATH}")
    config = Config(str(ALEMBIC_INI_PATH))
    # In-process migrations must not let env.py replace the application's log handlers.
    config.attributes["configure_logger"] = False
    return config


def acquire_bounded_xact_lock(sync_conn: Connection, key: int, timeout_s: int) -> None:
    """
    Take a transaction-level advisory lock, waiting at most ``timeout_s`` seconds (L-04, I4).

    The previous ``lock_timeout`` is restored so the statements that follow do not inherit it.
    """
    set_timeout = text("SELECT set_config('lock_timeout', :value, true)")
    previous = sync_conn.execute(text("SELECT current_setting('lock_timeout')")).scalar_one()
    # set_config instead of SET LOCAL: SET does not accept bound parameters.
    sync_conn.execute(set_timeout, {"value": f"{timeout_s}s"})
    sync_conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    sync_conn.execute(set_timeout, {"value": previous})


def _legacy_schema_drift(sync_conn: Connection) -> list[str] | None:
    """
    Detect databases created by the former ``create_all`` bootstrap (no ``alembic_version``).

    Returns ``None`` when the database is versioned or empty (normal upgrade path), otherwise
    the list of structural differences against the ORM metadata (empty list = in sync).
    """
    tables = set(inspect(sync_conn).get_table_names())
    if "alembic_version" in tables or not tables & set(Base.metadata.tables):
        return None

    structural_ops = {"add_table", "remove_table", "add_column", "remove_column"}
    drift: list[str] = []
    for diff in compare_metadata(MigrationContext.configure(sync_conn), Base.metadata):
        if isinstance(diff, tuple) and diff[0] in structural_ops:
            if diff[0] in ("add_table", "remove_table"):
                if diff[0] == "add_table" and diff[1].name in LEGACY_POST_BASELINE_TABLES:
                    continue
                drift.append(f"{diff[0]} {diff[1].name}")
            else:
                if (
                    diff[0] == "add_column"
                    and (diff[2], diff[3].name) in LEGACY_POST_BASELINE_COLUMNS
                ):
                    continue
                if (
                    diff[0] == "remove_column"
                    and (diff[2], diff[3].name) in LEGACY_REMOVED_BASELINE_COLUMNS
                ):
                    continue
                drift.append(f"{diff[0]} {diff[2]}.{diff[3].name}")
    return drift


async def _adopt_legacy_schema(conn: AsyncConnection, cfg: Config) -> None:
    """Stamp an unversioned database that matches the models; fail fast if it drifted."""
    drift = await conn.run_sync(_legacy_schema_drift)
    if drift:
        raise SchemaDriftError(
            "Database was created outside Alembic and differs from the ORM schema: "
            + ", ".join(drift)
            + ". Back it up and recreate it (local SQLite: delete the file and re-run the seed)."
        )
    if drift is not None:
        await asyncio.to_thread(command.stamp, cfg, BASELINE_REVISION)


async def migrate_to_head(engine: AsyncEngine) -> None:
    """
    Adopt a legacy schema if needed and upgrade the database behind ``engine`` to head.

    Shared by ``init_db()`` and the ``python -m app.core.migrate`` entry point. On PostgreSQL,
    drift detection and stamp are serialized across processes by the adoption lock; the upgrade
    itself is serialized by the migration lock taken in ``alembic/env.py``.
    """
    import app.models  # noqa: F401 - registers every ORM table on Base.metadata

    cfg = build_alembic_config()
    url = engine.url.render_as_string(hide_password=False)
    # Without this, env.py falls back to settings and could migrate a different database.
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

    if engine.dialect.name == "postgresql":
        async with engine.begin() as conn:
            await conn.run_sync(
                acquire_bounded_xact_lock,
                SCHEMA_ADOPTION_LOCK_KEY,
                settings.MIGRATION_LOCK_TIMEOUT_SECONDS,
            )
            await _adopt_legacy_schema(conn, cfg)
    else:
        async with engine.connect() as conn:
            await _adopt_legacy_schema(conn, cfg)

    # Alembic runs synchronously, in a worker thread outside the event loop.
    await asyncio.to_thread(command.upgrade, cfg, "head")


async def init_db() -> None:
    """
    Bring the database schema to the latest Alembic revision (ARQ: migrations-only schema).

    Unversioned databases created by the former ``create_all`` bootstrap are stamped at the
    baseline revision when their structure already matches the models; otherwise startup
    fails fast with the list of differences instead of patching tables in place.
    """
    global _db_initialized
    await migrate_to_head(async_engine)
    _db_initialized = True


async def ensure_db_ready() -> None:
    """Lazily applies pending migrations even outside of lifespan hooks."""
    global _db_initialized
    if not _db_initialized:
        async with _init_lock:
            if not _db_initialized:
                await init_db()


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields an asynchronous database session
    and guarantees its clean closure after request completion.
    """
    await ensure_db_ready()
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
