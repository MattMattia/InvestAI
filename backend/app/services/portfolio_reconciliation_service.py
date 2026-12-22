"""
Application service that persists portfolio reconciliations (Module 6.3 - Phase 1).

Loads the portfolio with its holdings, hands snapshots of them to the pure
`PortfolioReconciliationPlanner` (domain) and applies the resulting plan to the
ORM rows within the caller's database transaction. The caller commits.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.services.ingestion.data_cleaning_pipeline import CleanHoldingRecord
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
from app.services.portfolio_service import lock_portfolio_row, retail_portfolio_scope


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
            asset = AssetModel(
                **self._planner.build_asset_attributes(normalized_ticker, currency, meta)
            )
            db.add(asset)
            await db.flush()
        return asset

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
        for addition in plan.additions:
            record = addition.record
            asset = await self._ensure_asset_model(
                db=db,
                ticker=record.ticker,
                currency=record.currency,
                raw_fields=record.raw_fields,
            )
            new_holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=record.ticker,
                quantity=record.quantity,
                average_buy_price=addition.average_buy_price,
                current_price=addition.current_price,
            )
            new_holding.asset = asset
            portfolio.holdings.append(new_holding)

        for update in plan.updates:
            holding = holdings_by_ticker[update.ticker]
            holding.quantity = update.quantity
            holding.average_buy_price = update.average_buy_price
            if update.current_price is not None:
                holding.current_price = update.current_price
            if update.asset_currency is not None and holding.asset is not None:
                holding.asset.currency = update.asset_currency

        for ticker in plan.removals:
            holding = holdings_by_ticker[ticker]
            portfolio.holdings.remove(holding)
            await db.delete(holding)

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
        plan = self._planner.plan(snapshots, clean_records, mode, preserve_tickers)

        await self._apply_plan(db, portfolio, holdings_by_ticker, plan)
        portfolio.updated_at = datetime.now(UTC)
        await db.flush()

        return self._planner.build_report(
            portfolio_id=str(portfolio.id),
            mode=mode,
            plan=plan,
            total_holdings_after=len(portfolio.holdings),
        )
