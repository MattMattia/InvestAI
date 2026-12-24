"""
Mark-to-market price persistence (SEC: no client-triggered writes).

The backend background market sync is the only writer of holding prices. It persists the
last REAL price downloaded from a provider (Yahoo Finance .BA / Google Finance :BCBA), never
the simulated 5s micro-tick shown in the live view and never a static calibrated seed.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import MARKET_PRICE_SYNC_LOCK_KEY
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.order_settlement import resolve_settlement_currency
from app.models.asset import AssetModel
from app.models.holding import HoldingModel

logger = logging.getLogger("investai.market_price_sync")

_EXACT_SCALE = Decimal("0.00000001")
_MAX_EXACT_ABS = Decimal("1000000000000")


async def acquire_writer_slot(session: AsyncSession) -> bool:
    """
    Claim the single mark-to-market writer slot for the current transaction (L-04.1).

    Every uvicorn worker keeps its own in-memory quotes and runs the sync, but only one may
    write per cycle: on PostgreSQL the slot is a non-blocking transaction advisory lock,
    released at commit or rollback. SQLite only backs single-process development.
    """
    if session.get_bind().dialect.name != "postgresql":
        return True
    result = await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": MARKET_PRICE_SYNC_LOCK_KEY}
    )
    return bool(result.scalar_one())


class MarketPriceSync:
    """
    Writes the real price to every holding and asset of each ticker whose stored value
    differs. Quantizes each incoming price once to 1e-8 (ROUND_HALF_UP), uses that exact
    Decimal for SQL, and float(quantized) for metrics_payload comparison and write (I5).
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _valid_price(ticker: str, entry: Mapping[str, Any]) -> Decimal | None:
        raw = entry.get("price")
        if raw is None:
            return None
        try:
            dec = coerce_finite_decimal(raw, "price")
        except ValueError:
            logger.warning("market_price_sync_skipped_invalid ticker=%s price=%r", ticker, raw)
            return None
        if dec <= Decimal("0") or abs(dec) >= _MAX_EXACT_ABS:
            logger.warning("market_price_sync_skipped_bounds ticker=%s price=%s", ticker, dec)
            return None
        quantized = dec.quantize(_EXACT_SCALE, rounding=ROUND_HALF_UP)
        if quantized <= Decimal("0") or abs(quantized) >= _MAX_EXACT_ABS:
            logger.warning(
                "market_price_sync_skipped_quantized ticker=%s price=%s", ticker, quantized
            )
            return None
        return quantized

    @classmethod
    async def persist_in_session(
        cls,
        session: AsyncSession,
        real_prices: Mapping[str, Mapping[str, Any]],
    ) -> int:
        """
        Persist real prices within the caller's session and return how many tickers changed.
        Claims ``acquire_writer_slot`` inside the same transaction so concurrent writers skip
        cleanly and repeating the same snapshot writes 0 rows.
        """
        valid = {
            ticker: (price, entry)
            for ticker, entry in real_prices.items()
            if (price := cls._valid_price(ticker, entry)) is not None
        }
        if not valid:
            return 0

        if not await acquire_writer_slot(session):
            logger.debug("market_price_sync_skipped_other_writer")
            return 0

        written: set[str] = set()
        for ticker, (price, entry) in valid.items():
            asset = (
                await session.execute(select(AssetModel).where(AssetModel.ticker == ticker))
            ).scalar_one_or_none()
            quote_currency = PublicMarket10YProvider.quote_currency(ticker)
            asset_currency = resolve_settlement_currency(ticker, asset.currency if asset else None)
            # A peso quote must not overwrite the price of a position kept in dollars
            if quote_currency in (None, asset_currency):
                result = await session.execute(
                    update(HoldingModel)
                    .where(HoldingModel.asset_ticker == ticker)
                    .where(HoldingModel.current_price != price)
                    .values(current_price=price)
                )
                if result.rowcount:
                    written.add(ticker)

            payload_price = float(price)
            if (
                asset is not None
                and (asset.metrics_payload or {}).get("current_price") != payload_price
            ):
                asset.metrics_payload = cls._merged_payload(
                    asset.metrics_payload, payload_price, entry
                )
                asset.metrics_updated_at = datetime.now(UTC)
                written.add(ticker)
        await session.commit()

        if written:
            logger.info("market_prices_persisted tickers=%d", len(written))
        return len(written)

    async def persist(self, real_prices: Mapping[str, Mapping[str, Any]]) -> int:
        """
        Persist real prices and return how many tickers had at least one stale row.
        All tickers share one transaction: on failure nothing is written and the whole
        set is retried on the next cycle.
        """
        async with self._session_factory() as session:
            return await self.persist_in_session(session, real_prices)

    @staticmethod
    def _merged_payload(
        current: dict[str, Any] | None, price: float, entry: Mapping[str, Any]
    ) -> dict[str, Any]:
        payload = dict(current or {})
        payload["reference_price"] = price
        payload["current_price"] = price
        raw_prev = entry.get("previous_close")
        previous_close = 0.0
        if raw_prev is not None:
            try:
                prev_dec = coerce_finite_decimal(raw_prev, "previous_close")
                if prev_dec > Decimal("0"):
                    previous_close = float(prev_dec)
            except ValueError:
                previous_close = 0.0
        if previous_close > 0:
            change_nominal = round(price - previous_close, 2)
            payload["change_nominal"] = change_nominal
            payload["change_pct"] = round(change_nominal / previous_close * 100.0, 2)
        payload["updated_at"] = entry.get("observed_at") or datetime.now(UTC).isoformat()
        payload["data_source"] = entry.get("source") or "LIVE_PROVIDER"
        return payload
