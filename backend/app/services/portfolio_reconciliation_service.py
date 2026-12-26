"""
Application service that persists portfolio reconciliations (Module 6.3 - Phase 1).

Loads the portfolio with its holdings, hands snapshots of them to the pure
`PortfolioReconciliationPlanner` (domain) and applies the resulting plan to the
ORM rows within the caller's database transaction. The caller commits.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.services.ingestion.data_cleaning_pipeline import (
    CleanHoldingRecord,
    DataCleaningPipeline,
    classify_broker_record,
)
from app.domain.services.order_settlement import resolve_settlement_currency
from app.domain.services.portfolio_reconciliation import (
    PersistedHoldingSnapshot,
    PortfolioReconciliationPlanner,
    ReconciliationMode,
    ReconciliationPlan,
    ReconciliationPortfolioNotFoundError,
    ReconciliationReport,
)
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.services.portfolio_service import (
    lock_portfolio_row,
    retail_portfolio_scope,
    tickers_held_elsewhere,
)


def _index_holdings_by_ticker(holdings: Sequence[HoldingModel]) -> dict[str, HoldingModel]:
    """Map persisted holdings by normalized ticker (the last duplicate wins)."""
    indexed: dict[str, HoldingModel] = {}
    for holding in holdings:
        raw_ticker = getattr(holding, "asset_ticker", None) or getattr(holding, "ticker", "")
        indexed[str(raw_ticker).strip().upper()] = holding
    return indexed


def _snapshot_holding(ticker: str, holding: HoldingModel) -> PersistedHoldingSnapshot:
    asset = holding.asset
    return PersistedHoldingSnapshot(
        ticker=ticker,
        quantity=holding.quantity,
        average_buy_price=holding.average_buy_price,
        current_price=holding.current_price,
        has_asset=asset is not None,
        asset_currency=asset.currency if asset is not None else None,
        price_scale_unverified=bool(getattr(holding, "price_scale_unverified", False)),
    )


class PortfolioReconciliationService:
    """
    Synchronizes persisted portfolio holdings against validated broker records,
    delegating every reconciliation decision to the domain planner.
    """

    def __init__(self, planner: PortfolioReconciliationPlanner | None = None) -> None:
        self._planner = planner or PortfolioReconciliationPlanner()

    async def _ensure_asset_model(
        self,
        db: AsyncSession,
        ticker: str,
        currency: str,
        raw_fields: dict[str, Any] | None = None,
    ) -> AssetModel:
        """
        Ensure an `AssetModel` row exists for `ticker` before inserting a
        `HoldingModel` (satisfying the foreign key), creating it from the
        instrument metadata the planner infers.
        """
        normalized_ticker = ticker.strip().upper()
        meta = self._planner.resolve_asset_metadata(normalized_ticker, currency, raw_fields)

        result = await db.execute(select(AssetModel).where(AssetModel.ticker == normalized_ticker))
        asset = result.scalar_one_or_none()
        if asset is None:
            attrs = self._planner.build_asset_attributes(
                normalized_ticker,
                currency,
                meta,
                classify_broker_record(normalized_ticker, currency, raw_fields),
            )
            insert_fn = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            await db.execute(
                insert_fn(AssetModel)
                .values(**attrs)
                .on_conflict_do_nothing(index_elements=["ticker"])
            )
            asset = (
                await db.execute(select(AssetModel).where(AssetModel.ticker == normalized_ticker))
            ).scalar_one()
        return asset

    @staticmethod
    async def _align_with_stored_assets(
        db: AsyncSession, portfolio_id: str, records: Sequence[CleanHoldingRecord]
    ) -> tuple[list[CleanHoldingRecord], list[str]]:
        """
        Express each record in the quote unit and currency of its asset when it already exists.

        Assets are shared between users: a file can only change the currency of an asset that no
        other portfolio holds. Otherwise its price is discarded, never read in another currency.
        """
        tickers = {r.ticker.strip().upper() for r in records}
        rows = await db.execute(
            select(AssetModel.ticker, AssetModel.price_unit, AssetModel.currency).where(
                AssetModel.ticker.in_(tickers)
            )
        )
        stored = {ticker: (unit, currency) for ticker, unit, currency in rows.all()}
        held_elsewhere = await tickers_held_elsewhere(db, tickers, portfolio_id)

        aligned: list[CleanHoldingRecord] = []
        warnings: list[str] = []
        for record in records:
            ticker = record.ticker.strip().upper()
            if ticker not in stored:
                aligned.append(record)
                continue
            unit, raw_currency = stored[ticker]
            currency = resolve_settlement_currency(ticker, raw_currency)
            record, scale_warning = DataCleaningPipeline.align_to_stored_unit(record, unit)
            if scale_warning is not None:
                warnings.append(f"Row {record.row_number} ({ticker}): {scale_warning}")

            if record.currency != currency:
                if not record.currency_declared or record.avg_price is None:
                    record = record.model_copy(update={"currency": currency})
                elif ticker in held_elsewhere:
                    warnings.append(
                        f"Row {record.row_number} ({ticker}): el archivo informa el precio en "
                        f"{record.currency} y el activo está registrado en {currency}; se "
                        "importó la cantidad y se descartó el precio."
                    )
                    record = record.model_copy(
                        update={"currency": currency, "avg_price": None, "scale_verified": False}
                    )
            aligned.append(record)
        return aligned, warnings

    async def _load_owned_portfolio(
        self, db: AsyncSession, portfolio_id: str, user_id: str | UUID | None
    ) -> PortfolioModel:
        """Lock and load the portfolio with its holdings, enforcing anti-IDOR ownership."""
        stmt = (
            select(PortfolioModel)
            .where(PortfolioModel.id == str(portfolio_id), retail_portfolio_scope())
            .options(selectinload(PortfolioModel.holdings).selectinload(HoldingModel.asset))
        )
        result = await db.execute(lock_portfolio_row(stmt))
        portfolio = result.scalar_one_or_none()

        if portfolio is None or (user_id is not None and str(portfolio.user_id) != str(user_id)):
            raise ReconciliationPortfolioNotFoundError(f"Portfolio '{portfolio_id}' not found")
        return portfolio

    async def _apply_plan(
        self,
        db: AsyncSession,
        portfolio: PortfolioModel,
        holdings_by_ticker: dict[str, HoldingModel],
        plan: ReconciliationPlan,
    ) -> None:
        # Ensure all new assets in alphabetical ticker order before mutating rows (L-08c §2.2)
        assets_by_ticker: dict[str, AssetModel] = {}
        first_addition_by_ticker: dict[str, Any] = {}
        for addition in plan.additions:
            norm_ticker = addition.record.ticker.strip().upper()
            first_addition_by_ticker.setdefault(norm_ticker, addition.record)
        for norm_ticker in sorted(first_addition_by_ticker):
            rec = first_addition_by_ticker[norm_ticker]
            assets_by_ticker[norm_ticker] = await self._ensure_asset_model(
                db=db,
                ticker=rec.ticker,
                currency=rec.currency,
                raw_fields=rec.raw_fields,
            )

        for addition in plan.additions:
            record = addition.record
            asset = assets_by_ticker[record.ticker.strip().upper()]
            new_holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=record.ticker,
                quantity=record.quantity,
                average_buy_price=addition.average_buy_price,
                current_price=addition.current_price,
                price_scale_unverified=False,
                price_observed_at=None,
                version=1,
            )
            # Alignment only lets a different currency through when no other portfolio holds it
            if asset.currency != record.currency:
                asset.currency = record.currency
                asset.price_observed_at = None
            new_holding.asset = asset
            portfolio.holdings.append(new_holding)

        for update in plan.updates:
            holding = holdings_by_ticker[update.ticker]
            holding.quantity = update.quantity
            holding.average_buy_price = update.average_buy_price
            holding.version += 1
            if update.current_price is not None:
                holding.current_price = update.current_price
                holding.price_observed_at = None
            if update.clear_scale_unverified:
                holding.price_scale_unverified = False
            if update.asset_currency is not None and holding.asset is not None:
                if holding.asset.currency != update.asset_currency:
                    holding.asset.currency = update.asset_currency
                    holding.asset.price_observed_at = None
                    holding.price_observed_at = None

        for ticker in plan.removals:
            holding = holdings_by_ticker[ticker]
            portfolio.holdings.remove(holding)
            await db.delete(holding)

        if plan.additions or plan.updates or plan.removals:
            portfolio.version += 1

    async def reconcile_portfolio(
        self,
        db: AsyncSession,
        portfolio_id: str,
        clean_records: Sequence[CleanHoldingRecord],
        mode: ReconciliationMode = ReconciliationMode.SNAPSHOT,
        user_id: str | UUID | None = None,
        allow_empty_snapshot: bool = False,
        preserve_tickers: Collection[str] | None = None,
    ) -> ReconciliationReport:
        """
        Reconcile persisted holdings of `portfolio_id` against `clean_records`
        within the active database transaction.
        """
        self._planner.ensure_snapshot_allowed(mode, len(clean_records), allow_empty_snapshot)
        portfolio = await self._load_owned_portfolio(db, portfolio_id, user_id)

        holdings_by_ticker = _index_holdings_by_ticker(portfolio.holdings)
        snapshots = {
            ticker: _snapshot_holding(ticker, holding)
            for ticker, holding in holdings_by_ticker.items()
        }
        aligned_records, alignment_warnings = await self._align_with_stored_assets(
            db, str(portfolio.id), clean_records
        )
        plan = self._planner.plan(snapshots, aligned_records, mode, preserve_tickers)
        plan = replace(plan, warnings=(*alignment_warnings, *plan.warnings))

        await self._apply_plan(db, portfolio, holdings_by_ticker, plan)
        portfolio.updated_at = datetime.now(UTC)
        await db.flush()

        return self._planner.build_report(
            portfolio_id=str(portfolio.id),
            mode=mode,
            plan=plan,
            total_holdings_after=len(portfolio.holdings),
        )
