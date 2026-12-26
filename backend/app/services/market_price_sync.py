"""
Mark-to-market price persistence (SEC: no client-triggered writes, L-08c OBS-G1-09/08d).

The backend background market sync is the only writer of holding prices. It persists the
last REAL price downloaded from a provider (Yahoo Finance .BA / Google Finance :BCBA), never
the simulated 5s micro-tick shown in the live view and never a static calibrated seed.
Timestamps are strictly monotonic: an older ``observed_at`` never overwrites a newer stored price.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import MARKET_PRICE_SYNC_LOCK_KEY
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.order_settlement import resolve_settlement_currency
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel

logger = logging.getLogger("investai.market_price_sync")

_EXACT_SCALE = Decimal("0.00000001")
_MAX_EXACT_ABS = Decimal("1000000000000")


def _as_utc(value: datetime | None) -> datetime | None:
    """Interpret naive datetimes (as returned by SQLite) as UTC and convert aware datetimes to UTC."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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
    differs, enforcing ``observed_at`` monotonicity and non-blocking row locks (L-08c §2.4).
    Quantizes each incoming price once to 1e-8 (ROUND_HALF_UP), uses that exact Decimal for
    SQL, and float(quantized) for metrics_payload comparison and write (I5).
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

    @staticmethod
    def _valid_observed_at(ticker: str, entry: Mapping[str, Any]) -> datetime | None:
        """Require a timezone-aware ISO-8601 observed_at; never fall back to now() (OBS-G1-09)."""
        raw = entry.get("observed_at")
        if raw is None:
            logger.warning("market_price_sync_skipped_missing_observed_at ticker=%s", ticker)
            return None
        if isinstance(raw, datetime):
            parsed = raw
        elif isinstance(raw, str):
            text_val = raw.strip()
            if not text_val:
                logger.warning("market_price_sync_skipped_empty_observed_at ticker=%s", ticker)
                return None
            try:
                parsed = datetime.fromisoformat(text_val)
            except ValueError:
                logger.warning(
                    "market_price_sync_skipped_invalid_observed_at ticker=%s observed_at=%r",
                    ticker,
                    raw,
                )
                return None
        else:
            logger.warning(
                "market_price_sync_skipped_invalid_observed_at ticker=%s observed_at=%r",
                ticker,
                raw,
            )
            return None

        if parsed.tzinfo is None or parsed.utcoffset() is None:
            logger.warning(
                "market_price_sync_skipped_naive_observed_at ticker=%s observed_at=%r",
                ticker,
                raw,
            )
            return None
        return parsed.astimezone(UTC)

    @classmethod
    async def persist_in_session(
        cls,
        session: AsyncSession,
        real_prices: Mapping[str, Mapping[str, Any]],
    ) -> int:
        """
        Persist real prices within the caller's session and return how many tickers had at
        least one changed price. Never waits on row locks (SKIP LOCKED on PostgreSQL) and
        commits even when returning 0 so ``price_observed_at`` advances cleanly.
        """
        valid: dict[str, tuple[Decimal, datetime, Mapping[str, Any]]] = {}
        for ticker, entry in real_prices.items():
            price = cls._valid_price(ticker, entry)
            if price is None:
                continue
            obs = cls._valid_observed_at(ticker, entry)
            if obs is None:
                continue
            valid[ticker] = (price, obs, entry)

        if not valid:
            return 0

        if not await acquire_writer_slot(session):
            logger.debug("market_price_sync_skipped_other_writer")
            return 0

        is_pg = session.get_bind().dialect.name == "postgresql"

        # Step 2: lock candidate assets in ticker order without waiting; drop stale timestamps.
        asset_stmt = (
            select(AssetModel)
            .where(AssetModel.ticker.in_(sorted(valid)))
            .order_by(AssetModel.ticker)
        )
        if is_pg:
            asset_stmt = asset_stmt.with_for_update(key_share=True, skip_locked=True)
        assets = (await session.execute(asset_stmt)).scalars().all()

        candidates: list[tuple[str, AssetModel, Decimal, datetime, Mapping[str, Any]]] = []
        eligible_holding_specs: dict[str, tuple[Decimal, datetime]] = {}
        for asset in assets:
            ticker = asset.ticker
            price, obs, entry = valid[ticker]
            stored_obs = _as_utc(asset.price_observed_at)
            if stored_obs is not None and stored_obs > obs:
                continue
            candidates.append((ticker, asset, price, obs, entry))

            quote_currency = PublicMarket10YProvider.quote_currency(ticker)
            asset_currency = resolve_settlement_currency(ticker, asset.currency)
            # A peso quote must not overwrite the price of a position kept in dollars.
            if quote_currency in (None, asset_currency):
                eligible_holding_specs[ticker] = (price, obs)

        if not candidates:
            await session.commit()
            return 0

        # Step 3: lock only portfolios that actually have a holding eligible to change.
        locked_portfolio_ids: list[str] = []
        if eligible_holding_specs:
            filters = [
                and_(
                    HoldingModel.asset_ticker == ticker,
                    or_(
                        HoldingModel.price_observed_at.is_(None),
                        HoldingModel.price_observed_at <= obs,
                    ),
                    or_(
                        HoldingModel.current_price != price,
                        HoldingModel.price_observed_at.is_(None),
                    ),
                )
                for ticker, (price, obs) in eligible_holding_specs.items()
            ]
            candidate_pids = list(
                (
                    await session.execute(
                        select(HoldingModel.portfolio_id).where(or_(*filters)).distinct()
                    )
                )
                .scalars()
                .all()
            )
            if candidate_pids:
                port_stmt = (
                    select(PortfolioModel.id)
                    .where(PortfolioModel.id.in_(candidate_pids))
                    .order_by(PortfolioModel.id)
                )
                if is_pg:
                    port_stmt = port_stmt.with_for_update(key_share=True, skip_locked=True)
                locked_portfolio_ids = list((await session.execute(port_stmt)).scalars().all())

        written: set[str] = set()

        # Step 4: update holdings on locked portfolios only.
        if locked_portfolio_ids and eligible_holding_specs:
            # Inspect under portfolio lock which tickers will change current_price (not just obs).
            locked_rows = (
                await session.execute(
                    select(
                        HoldingModel.asset_ticker,
                        HoldingModel.current_price,
                        HoldingModel.price_observed_at,
                    ).where(
                        HoldingModel.portfolio_id.in_(locked_portfolio_ids),
                        HoldingModel.asset_ticker.in_(list(eligible_holding_specs)),
                    )
                )
            ).all()
            price_changing_tickers: set[str] = set()
            for row_ticker, row_price, row_obs in locked_rows:
                target_price, target_obs = eligible_holding_specs[row_ticker]
                norm_row_obs = _as_utc(row_obs)
                if (norm_row_obs is None or norm_row_obs <= target_obs) and (
                    row_price != target_price
                ):
                    price_changing_tickers.add(row_ticker)

            for ticker, (price, obs) in eligible_holding_specs.items():
                result = await session.execute(
                    update(HoldingModel)
                    .where(HoldingModel.asset_ticker == ticker)
                    .where(HoldingModel.portfolio_id.in_(locked_portfolio_ids))
                    .where(
                        or_(
                            HoldingModel.price_observed_at.is_(None),
                            HoldingModel.price_observed_at <= obs,
                        )
                    )
                    .where(
                        or_(
                            HoldingModel.current_price != price,
                            HoldingModel.price_observed_at.is_(None),
                        )
                    )
                    .values(current_price=price, price_observed_at=obs)
                )
                if result.rowcount and ticker in price_changing_tickers:
                    written.add(ticker)

        # Step 5: always advance assets.price_observed_at; update metrics_payload only if price changed.
        for ticker, asset, price, obs, entry in candidates:
            asset.price_observed_at = obs
            payload_price = float(price)
            if (asset.metrics_payload or {}).get("current_price") != payload_price:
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
