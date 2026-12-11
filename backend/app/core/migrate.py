"""
One-shot migration entry point (L-04, D2): ``python -m app.core.migrate``.

Used by the ``migrator`` Compose services. Runs the same adoption and upgrade path as
``init_db()`` and exits non-zero on any failure so dependent services never start.
"""

import asyncio
import logging
import sys

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import migrate_to_head

logger = logging.getLogger("investai.migrate")


async def _migrate() -> None:
    engine = create_async_engine(settings.ASYNC_DATABASE_URI, poolclass=NullPool)
    try:
        await migrate_to_head(engine)
    finally:
        await engine.dispose()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(_migrate())
    except Exception:
        logger.exception("Database migration failed")
        return 1
    logger.info("Database schema is at head")
    return 0


if __name__ == "__main__":
    sys.exit(main())
