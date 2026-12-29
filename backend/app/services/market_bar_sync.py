"""
Real OHLCV bar persistence into ``market_bars`` (L-09, T-2.1.4 / Spec 01 §2.3).

Only the market sync leader invokes ``MarketBarSync.persist_bars``, after publishing a
snapshot and outside any portfolio transaction or row lock. Each call opens its own short
database session, enforces the full defense-in-depth validation filter (source, timezone,
closure margin, 5m cadence, 1d normalization, finite coherent OHLCV, non-US USD, non-null
origin), converts numbers to Decimal from str, and writes idempotently via
``INSERT ... ON CONFLICT (ticker, timeframe, timestamp) DO NOTHING`` in parameter-safe
batches for PostgreSQL and SQLite.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.ports.market_state_store import RealBarInput
from app.domain.services.market_data_provider import (
    BYMA_CURATED_UNIVERSE_MAP,
    PublicMarket10YProvider,
    evaluate_real_bar_for_persistence,
)
from app.domain.services.session_manager import MultiCalendarSessionManager
from app.infrastructure.db.models.market_data import MarketBarModel

logger = logging.getLogger("investai.market_bar_sync")

# Each inserted row binds 10 columns:
# (ticker, timeframe, timestamp, open_price, high_price, low_price, close_price,
#  volume, vwap, session_type).
# SQLite legacy SQLITE_MAX_VARIABLE_NUMBER is 999 -> 90 * 10 = 900 <= 999.
# PostgreSQL / asyncpg bind limit is 32,767 -> 500 * 10 = 5,000 << 32,767.
_SQLITE_BATCH_SIZE = 90
_POSTGRES_BATCH_SIZE = 500


def _batch_size_for_dialect(dialect_name: str) -> int:
    if dialect_name == "postgresql":
        return _POSTGRES_BATCH_SIZE
    return _SQLITE_BATCH_SIZE


class MarketBarSync:
    """
    Idempotent persistence sink for closed real OHLCV bars (``RealBarsSink``).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] | None = None,
        session_manager: MultiCalendarSessionManager | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self._session_manager = session_manager

    def _now_utc(self) -> datetime:
        raw = self._clock() if self._clock is not None else PublicMarket10YProvider._CLOCK()
        return raw.astimezone(UTC)

    def _prepare_rows(
        self,
        bars: Sequence[RealBarInput | Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        now_utc = self._now_utc()
        mgr = (
            self._session_manager
            if self._session_manager is not None
            else MultiCalendarSessionManager(
                clock=lambda: now_utc,
                catalog=BYMA_CURATED_UNIVERSE_MAP,
            )
        )
        rows: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, datetime]] = set()
        for raw_bar in bars:
            check = evaluate_real_bar_for_persistence(
                raw_bar,
                now_utc=now_utc,
                session_manager=mgr,
            )
            if check.status != "valid" or check.bar is None:
                continue
            valid = check.bar
            pk = (valid.ticker, valid.timeframe, valid.timestamp)
            if pk in seen_keys:
                continue
            seen_keys.add(pk)
            rows.append(
                {
                    "ticker": valid.ticker,
                    "timeframe": valid.timeframe,
                    "timestamp": valid.timestamp,
                    "open_price": valid.open_price,
                    "high_price": valid.high_price,
                    "low_price": valid.low_price,
                    "close_price": valid.close_price,
                    "volume": valid.volume,
                    "vwap": valid.vwap,
                    "session_type": valid.session_type,
                }
            )
        return rows

    async def persist_bars(
        self,
        bars: Sequence[RealBarInput | Mapping[str, Any]],
    ) -> int:
        """
        Validate, normalize, and persist closed real bars in a short dedicated session.
        Returns the count of newly inserted rows (conflict-skipped rows are not counted).
        """
        if not bars:
            return 0
        rows = self._prepare_rows(bars)
        if not rows:
            return 0

        inserted = 0
        async with self._session_factory() as session:
            dialect_name = session.get_bind().dialect.name
            if dialect_name == "postgresql":
                insert_fn = pg_insert
            elif dialect_name == "sqlite":
                insert_fn = sqlite_insert
            else:
                raise RuntimeError(
                    f"Unsupported database dialect for MarketBarSync: {dialect_name}"
                )

            batch_size = _batch_size_for_dialect(dialect_name)
            for start in range(0, len(rows), batch_size):
                chunk = rows[start : start + batch_size]
                stmt = (
                    insert_fn(MarketBarModel)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=["ticker", "timeframe", "timestamp"])
                )
                result = await session.execute(stmt)
                if result.rowcount and result.rowcount > 0:
                    inserted += int(result.rowcount)

            await session.commit()

        if inserted:
            logger.info("market_bars_persisted inserted=%d candidates=%d", inserted, len(rows))
        return inserted
