"""
Async Alembic migration environment for InvestAI (Module 8.1 - Phase 1).
Supports multi-dialect migrations (PostgreSQL + asyncpg / SQLite + aiosqlite),
declarative naming convention governance, and event-loop-safe execution.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from logging.config import fileConfig
from typing import Any

import app.models  # noqa: F401 - ensures all domain models register on Base.metadata
from alembic import context
from alembic.config import Config
from app.core.config import settings
from app.core.database import MIGRATION_LOCK_KEY, Base, acquire_bounded_xact_lock
from sqlalchemy import Connection, column, literal_column, pool, select, table, text
from sqlalchemy.ext.asyncio import async_engine_from_config

logger = logging.getLogger("alembic.env")

PLACEHOLDER_DB_URL: str = "driver://user:pass@localhost/dbname"

# Target metadata for 'autogenerate' support bound to PostgreSQL naming conventions
target_metadata = Base.metadata


def normalize_async_database_url(url: str) -> str:
    """
    Validate and convert any database URL into its asynchronous driver equivalent:
    - postgres:// or postgresql:// -> postgresql+asyncpg://
    - sqlite:// -> sqlite+aiosqlite://
    - Preserves postgresql+asyncpg:// and sqlite+aiosqlite:// intact.
    Rejects empty strings and strings with ASCII control characters.
    """
    if not isinstance(url, str) or isinstance(url, bool):
        raise ValueError("Database URL must be a non-boolean string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Database URL contains illegal control characters.")

    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Database URL cannot be empty.")

    if cleaned.startswith("postgres://"):
        return "postgresql+asyncpg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+asyncpg://" + cleaned[len("postgresql://") :]
    if cleaned.startswith("sqlite://") and not cleaned.startswith("sqlite+aiosqlite://"):
        return "sqlite+aiosqlite://" + cleaned[len("sqlite://") :]

    return cleaned


def resolve_alembic_database_url(alembic_cfg: Config | None = None) -> str:
    """
    Resolve the active database URL for Alembic migrations, falling back to
    application settings if alembic.ini contains the default placeholder.
    Safely escapes '%' as '%%' in ConfigParser to avoid InterpolationSyntaxError
    with percent-encoded credentials.
    """
    raw_url: str | None = None
    if alembic_cfg is not None:
        try:
            raw_url = alembic_cfg.get_main_option("sqlalchemy.url")
        except Exception:
            raw_url = None

    if not raw_url or raw_url.strip() in ("", PLACEHOLDER_DB_URL):
        raw_url = settings.DATABASE_URL or settings.ASYNC_DATABASE_URI

    normalized = normalize_async_database_url(raw_url)

    if alembic_cfg is not None:
        escaped_url = normalized.replace("%", "%%")
        alembic_cfg.set_main_option("sqlalchemy.url", escaped_url)

    return normalized


def _sqlite_foreign_key_violations(connection: Connection) -> Counter[str]:
    """
    Count foreign key violations under an identity that survives a migration.

    PRAGMA foreign_key_check reports implicit rowids and constraint positions, and both change
    when batch_alter_table rebuilds a table. Each violation is therefore described by its primary
    key and its foreign key columns, so runs before and after the migration are comparable.
    """
    rows = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
    quote = connection.dialect.identifier_preparer.quote_identifier
    pk_columns: dict[str, list[str]] = {}
    fk_columns: dict[tuple[str, int], list[str]] = {}
    for table_name in {row[0] for row in rows}:
        info = connection.execute(text(f"PRAGMA table_info({quote(table_name)})")).fetchall()
        pk_columns[table_name] = [c[1] for c in sorted(info, key=lambda c: c[5]) if c[5]]
        fks = connection.execute(text(f"PRAGMA foreign_key_list({quote(table_name)})")).fetchall()
        for fk in sorted(fks, key=lambda fk: (fk[0], fk[1])):
            fk_columns.setdefault((table_name, fk[0]), []).append(fk[3])

    violations: Counter[str] = Counter()
    for table_name, rowid, parent, fk_id in rows:
        columns = pk_columns[table_name]
        key: tuple[Any, ...] | None = None
        if rowid is not None and columns:  # rowid is NULL in WITHOUT ROWID tables
            pk_query = (
                select(*(column(name) for name in columns))
                .select_from(table(table_name))
                .where(literal_column("rowid") == rowid)
            )
            key = tuple(connection.execute(pk_query).one())
        fk_label = ", ".join(fk_columns[table_name, fk_id])
        violations[f"{table_name}{key} ({fk_label}) -> {parent}"] += 1
    return violations


def _summarize_violations(violations: Counter[str], limit: int = 20) -> str:
    listed = sorted(violations.elements())
    suffix = f" and {len(listed) - limit} more" if len(listed) > limit else ""
    return "; ".join(listed[:limit]) + suffix


def _restore_sqlite_foreign_keys(connection: Connection, enabled: bool) -> None:
    """Restore PRAGMA foreign_keys outside any transaction, where SQLite would ignore it."""
    if connection.in_transaction():
        connection.rollback()
    connection.execute(text(f"PRAGMA foreign_keys={'ON' if enabled else 'OFF'}"))
    connection.commit()


def do_run_migrations(connection: Connection) -> None:
    """
    Configure migration context and execute pending revision steps inside a transaction.
    Enables render_as_batch=True for SQLite dialects to support table alterations.
    """
    is_sqlite = connection.dialect.name == "sqlite"
    if not is_sqlite:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            render_as_batch=False,
        )

        with context.begin_transaction():
            if connection.dialect.name == "postgresql":
                # Serializes every online run (CLI, migrator, init_db); released on commit (L-04, I4).
                acquire_bounded_xact_lock(
                    connection, MIGRATION_LOCK_KEY, settings.MIGRATION_LOCK_TIMEOUT_SECONDS
                )
            context.run_migrations()
        return

    # SQLite batch_alter_table drops and recreates tables; with PRAGMA foreign_keys=ON,
    # DROP TABLE triggers ON DELETE CASCADE and silently deletes child rows (L-36, spec 02 §4).
    if connection.in_transaction():
        raise RuntimeError(
            "SQLite migrations require a connection with no open transaction so "
            "PRAGMA foreign_keys can be disabled safely."
        )

    original_fk = connection.execute(text("PRAGMA foreign_keys")).scalar()
    connection.commit()

    try:
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.commit()

        current_fk = connection.execute(text("PRAGMA foreign_keys")).scalar()
        connection.commit()
        if current_fk != 0:
            raise RuntimeError(
                f"Failed to disable SQLite PRAGMA foreign_keys before migration "
                f"(expected 0, got {current_fk!r})."
            )

        # The app never enables foreign_keys on SQLite, so orphans may predate this run. They are
        # reported but do not block it; only violations introduced by the migrations fail.
        preexisting = _sqlite_foreign_key_violations(connection)
        connection.commit()
        if preexisting:
            logger.warning(
                "SQLite database already holds %d foreign key violation(s) not caused by this run: %s",
                preexisting.total(),
                _summarize_violations(preexisting),
            )

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            render_as_batch=True,
        )

        with context.begin_transaction():
            context.run_migrations()

        introduced = _sqlite_foreign_key_violations(connection) - preexisting
        connection.commit()
        if introduced:
            raise RuntimeError(
                f"SQLite PRAGMA foreign_key_check failed: this migration run introduced "
                f"{introduced.total()} violation(s): {_summarize_violations(introduced)}. "
                "The schema changes are already committed; restore a copy of the database file "
                "taken before the migration."
            )
    except BaseException:
        try:
            _restore_sqlite_foreign_keys(connection, bool(original_fk))
        except Exception:
            # Logged, not raised: the original migration error must reach the caller.
            logger.exception("Could not restore SQLite PRAGMA foreign_keys after a failed run")
        raise
    _restore_sqlite_foreign_keys(connection, bool(original_fk))


def run_migrations_offline(alembic_cfg: Config | None = None) -> None:
    """
    Run migrations in 'offline' mode, generating SQL scripts directly
    without acquiring a live server connection.
    """
    cfg = alembic_cfg if alembic_cfg is not None else (getattr(context, "config", None))
    url = resolve_alembic_database_url(cfg)
    is_sqlite = url.startswith("sqlite")

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        compare_server_default=True,
        render_as_batch=is_sqlite,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations(alembic_cfg: Config | None = None) -> None:
    """
    Asynchronously acquire an engine connection and run migrations.
    Reuses pre-injected connections without disposing them, or creates and
    disposes an ephemeral NullPool async engine.
    """
    cfg = alembic_cfg if alembic_cfg is not None else (getattr(context, "config", None))
    url = resolve_alembic_database_url(cfg)

    injected_conn: Any = None
    if cfg is not None and hasattr(cfg, "attributes"):
        injected_conn = cfg.attributes.get("connection")

    if injected_conn is not None:
        if hasattr(injected_conn, "run_sync"):
            await injected_conn.run_sync(do_run_migrations)
        else:
            do_run_migrations(injected_conn)
        return

    section_name = getattr(cfg, "config_ini_section", "alembic") if cfg is not None else "alembic"
    cfg_section = dict(cfg.get_section(section_name, {})) if cfg is not None else {}
    cfg_section["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        cfg_section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online(alembic_cfg: Config | None = None) -> None:
    """
    Run migrations in 'online' mode. Safely handles running event loops
    via a separate thread executor to prevent 'asyncio.run() cannot be called
    from a running event loop' errors.
    """
    cfg = alembic_cfg if alembic_cfg is not None else (getattr(context, "config", None))

    injected_conn: Any = None
    if cfg is not None and hasattr(cfg, "attributes"):
        injected_conn = cfg.attributes.get("connection")

    if injected_conn is not None and not hasattr(injected_conn, "run_sync"):
        do_run_migrations(injected_conn)
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: asyncio.run(run_async_migrations(cfg)))
            future.result()
    else:
        asyncio.run(run_async_migrations(cfg))


def _is_alembic_running() -> bool:
    """Detect whether this module was invoked directly by the Alembic CLI runner."""
    try:
        return hasattr(context, "config") and context.config is not None
    except Exception:
        return False


if _is_alembic_running():
    _cfg = context.config
    if (
        _cfg.attributes.get("configure_logger", True)
        and _cfg.config_file_name is not None
        and os.path.exists(_cfg.config_file_name)
    ):
        fileConfig(_cfg.config_file_name, disable_existing_loggers=False)

    if context.is_offline_mode():
        run_migrations_offline(_cfg)
    else:
        run_migrations_online(_cfg)
