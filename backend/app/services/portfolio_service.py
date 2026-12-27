import uuid
from collections.abc import Collection, Mapping
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, Select, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.models.asset import (
    Asset,
    AssetType,
    Currency,
    Sector,
    classify_byma_instrument,
    normalize_asset_type,
    normalize_sector,
)
from app.domain.models.portfolio import Holding, InvestorProfile, Portfolio
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.order_settlement import resolve_settlement_currency
from app.domain.services.portfolio_valuation import (
    PortfolioValuation,
    RealQuote,
    valuate_portfolio,
)
from app.domain.services.session_manager import MultiCalendarSessionManager
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.portfolio import (
    AssetResponse,
    HoldingResponse,
    PortfolioListItemResponse,
    PortfolioResponse,
)
from app.schemas.user import UserRole

FX_UNAVAILABLE_DETAIL = (
    "No hay tipo de cambio CCL real disponible para consolidar posiciones bimonetarias."
)


def retail_portfolio_scope() -> ColumnElement[bool]:
    """Bridge guard restricting retail endpoints to personal portfolios (L-36, T-6.1.2)."""
    return PortfolioModel.organization_id.is_(None)


def lock_portfolio_row(
    stmt: Select[tuple[PortfolioModel]],
) -> Select[tuple[PortfolioModel]]:
    """
    Lock the selected portfolio until the transaction ends and refresh its loaded state.

    ``FOR NO KEY UPDATE`` excludes other writers and deletes, but lets concurrent inserts that
    only reference the portfolio (new orders, risk snapshots) proceed.
    """
    return stmt.with_for_update(key_share=True).execution_options(populate_existing=True)


async def get_user_portfolio_or_404(
    portfolio_id: str,
    user_or_id: UserModel | uuid.UUID | str,
    db: AsyncSession,
    is_admin: bool = False,
    for_update: bool = False,
) -> PortfolioModel:
    """
    Fetches a portfolio with eager-loaded holdings and assets, enforcing strict
    multi-tenant ownership isolation (anti-IDOR/BOLA).
    Allows cross-tenant visibility exclusively for UserRole.ADMIN.
    Raises HTTP 404 ("Portfolio not found") if missing or owned by another tenant
    to prevent resource enumeration.

    Every writer of cash or holdings passes ``for_update=True`` before reading what it will
    overwrite: the portfolio row is the lock that serializes them, always taken before any
    order row. Attributes already loaded in the session are refreshed, so call it before
    changing them. SQLite ignores the lock clause.
    """
    if isinstance(user_or_id, UserModel):
        uid_str = str(user_or_id.id)
        role_val = (
            user_or_id.role.value if isinstance(user_or_id.role, UserRole) else str(user_or_id.role)
        )
        is_admin = is_admin or (role_val == UserRole.ADMIN.value)
    else:
        uid_str = str(user_or_id)

    stmt = (
        select(PortfolioModel)
        .where(PortfolioModel.id == str(portfolio_id), retail_portfolio_scope())
        .options(selectinload(PortfolioModel.holdings).selectinload(HoldingModel.asset))
    )
    if for_update:
        if not is_admin:
            # Never lock a row that belongs to another tenant.
            stmt = stmt.where(PortfolioModel.user_id == uid_str)
        stmt = lock_portfolio_row(stmt)
    result = await db.execute(stmt)
    portfolio = result.scalar_one_or_none()

    if not portfolio:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Portfolio not found",
        )

    if not is_admin and str(portfolio.user_id) != uid_str:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Portfolio not found",
        )

    return portfolio


async def tickers_held_elsewhere(
    db: AsyncSession, tickers: Collection[str], portfolio_id: str
) -> set[str]:
    """
    Tickers that any other portfolio, of any user, also holds.

    Assets are shared between users, so changing one is only safe when nobody else holds it.
    Only the ticker is read: callers must not expose who holds it.
    """
    rows = await db.scalars(
        select(HoldingModel.asset_ticker)
        .where(HoldingModel.asset_ticker.in_(tickers), HoldingModel.portfolio_id != portfolio_id)
        .distinct()
    )
    return set(rows.all())


async def ensure_asset(
    db: AsyncSession,
    ticker: str,
    asset_type: str | None = None,
    currency: str = "ARS",
    name: str | None = None,
    sector: str = "OTHER",
    market: str = "BYMA",
    *,
    strict_unknown: bool = False,
) -> AssetModel:
    """Finds an existing asset by ticker or inserts a new one with canonical taxonomy."""
    t = ticker.strip().upper()
    stmt = select(AssetModel).where(AssetModel.ticker == t)
    result = await db.execute(stmt)
    asset = result.scalar_one_or_none()

    if not asset:
        classified = classify_byma_instrument(t, declared_type=asset_type)
        if strict_unknown and classified.asset_type == AssetType.UNKNOWN:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Tipo de activo inválido o ausente para el ticker desconocido '{t}'. "
                    "Indique un asset_type válido (EQUITY, CEDEAR, BOND_SOVEREIGN, "
                    "BOND_CORPORATE o TREASURY_BILL)."
                ),
            )

        if classified.currency == Currency.USD:
            resolved_currency = "USD"
        else:
            resolved_currency = resolve_settlement_currency(t, currency)

        normalized_input_sector = normalize_sector(sector)
        resolved_sector = (
            normalized_input_sector
            if normalized_input_sector != Sector.OTHER
            else classified.sector
        )

        resolved_market = market.strip().upper() if market else "BYMA"
        resolved_calendar = (
            MultiCalendarSessionManager()
            .resolve_calendar(
                ticker=t,
                asset_type=classified.asset_type.value,
                market=resolved_market,
            )
            .calendar.value
        )

        insert_fn = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        await db.execute(
            insert_fn(AssetModel)
            .values(
                ticker=t,
                name=name or t,
                asset_type=classified.asset_type.value,
                currency=resolved_currency,
                sector=resolved_sector.value,
                market=resolved_market,
                market_calendar=resolved_calendar,
                price_unit=classified.price_unit,
            )
            .on_conflict_do_nothing(index_elements=["ticker"])
        )
        asset = (await db.execute(select(AssetModel).where(AssetModel.ticker == t))).scalar_one()

    return asset


def orm_to_domain_portfolio(
    p_model: PortfolioModel,
    investor_profile: InvestorProfile | None = None,
) -> Portfolio:
    """Converts a persisted PortfolioModel into a pure domain Portfolio entity."""
    if investor_profile is None:
        try:
            profile_val = getattr(p_model, "investor_profile", "MODERATE")
            investor_profile = InvestorProfile(profile_val)
        except Exception:
            investor_profile = InvestorProfile.MODERATE

    domain_holdings: list[Holding] = []

    for h in p_model.holdings:
        asset_model = h.asset
        at = normalize_asset_type(asset_model.asset_type if asset_model else None)
        sec = normalize_sector(asset_model.sector if asset_model else None)
        resolved_curr = resolve_settlement_currency(
            h.asset_ticker,
            asset_model.currency if asset_model else None,
        )
        cur = Currency.USD if resolved_curr == "USD" else Currency.ARS
        raw_unit = getattr(asset_model, "price_unit", 1) if asset_model else 1
        price_unit = raw_unit if raw_unit in (1, 100) else 1

        domain_asset = Asset(
            ticker=h.asset_ticker,
            name=asset_model.name if asset_model else h.asset_ticker,
            asset_type=at,
            currency=cur,
            sector=sec,
            country="AR",
            cedear_ratio=asset_model.cedear_ratio if asset_model else None,
            underlying_ticker=asset_model.underlying_ticker if asset_model else None,
            price_unit=price_unit,
        )

        domain_holdings.append(
            Holding(
                asset=domain_asset,
                quantity=h.quantity,
                average_buy_price=h.average_buy_price,
                current_price=h.current_price,
                currency=cur,
                price_scale_unverified=bool(getattr(h, "price_scale_unverified", False)),
            )
        )

    return Portfolio(
        id=p_model.id,
        name=p_model.name,
        investor_profile=investor_profile,
        holdings=domain_holdings,
        cash_balance_ars=p_model.cash_balance_ars,
        cash_balance_usd=p_model.cash_balance_usd,
    )


def valuate_portfolio_model(
    p_model: PortfolioModel,
    *,
    fx_ccl_override: Decimal | float | None = None,
    custom_prices: Mapping[str, Any] | None = None,
) -> PortfolioValuation:
    """Evaluate a persisted PortfolioModel through the single domain valuation function."""
    domain_portfolio = orm_to_domain_portfolio(p_model)
    real_quotes = PublicMarket10YProvider.real_quotes_for_valuation()
    if custom_prices:
        real_quotes = dict(real_quotes)
        for ticker, px in custom_prices.items():
            px_dec = coerce_finite_decimal(px, "custom_price")
            if px_dec > Decimal("0"):
                real_quotes[ticker.strip().upper()] = RealQuote(price=px_dec, freshness="LIVE")
    fx_snapshot = PublicMarket10YProvider.fx_snapshot_for_valuation(fx_ccl_override=fx_ccl_override)
    return valuate_portfolio(domain_portfolio, real_quotes, fx_snapshot)


def _holding_model_to_response(
    h_model: HoldingModel,
    hv: Any,
) -> HoldingResponse:
    asset_dto = None
    if h_model.asset is not None:
        asset_dto = AssetResponse(
            ticker=h_model.asset.ticker,
            name=h_model.asset.name,
            asset_type=h_model.asset.asset_type,
            currency=h_model.asset.currency,
            sector=h_model.asset.sector,
            market=h_model.asset.market,
            price_unit=getattr(h_model.asset, "price_unit", 1),
            cedear_ratio=h_model.asset.cedear_ratio,
            underlying_ticker=h_model.asset.underlying_ticker,
        )
    return HoldingResponse(
        id=h_model.id,
        portfolio_id=h_model.portfolio_id,
        asset_ticker=h_model.asset_ticker,
        version=h_model.version,
        quantity=hv.quantity,
        average_buy_price=hv.average_buy_price,
        current_price=hv.current_price,
        price_unit=hv.price_unit,
        price_freshness=hv.price_freshness,
        price_is_real=hv.price_is_real,
        market_value_native=hv.market_value_native,
        total_cost_native=hv.total_cost_native,
        unrealized_pnl_native=hv.unrealized_pnl_native,
        total_cost=hv.total_cost_ars,
        market_value=hv.market_value_ars,
        unrealized_pnl=hv.unrealized_pnl_ars,
        unrealized_pnl_pct=hv.unrealized_pnl_pct,
        market_value_usd=hv.market_value_usd,
        weight_pct=hv.weight_pct,
        scale_warning=hv.scale_warning,
        asset=asset_dto,
    )


def build_portfolio_list_item(
    p_model: PortfolioModel,
    fx_ccl: Decimal | float | None = None,
) -> PortfolioListItemResponse:
    """Assemble a PortfolioListItemResponse using the exact same valuation as detail."""
    val = valuate_portfolio_model(p_model, fx_ccl_override=fx_ccl)
    cash_ars = coerce_finite_decimal(p_model.cash_balance_ars, "cash_balance_ars")
    cash_usd = coerce_finite_decimal(p_model.cash_balance_usd, "cash_balance_usd")
    return PortfolioListItemResponse(
        id=str(p_model.id),
        user_id=str(p_model.user_id),
        name=p_model.name,
        investor_profile=getattr(p_model, "investor_profile", "MODERATE"),
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
        total_market_value_ars=val.total_market_value_ars,
        total_market_value_usd=val.total_market_value_usd,
        total_cost_ars=val.total_cost_ars,
        unrealized_pnl_ars=val.unrealized_pnl_ars,
        unrealized_pnl_pct=val.unrealized_pnl_pct,
        subtotal_ars=val.subtotal_ars,
        subtotal_usd=val.subtotal_usd,
        fx_ccl_used=val.fx_ccl_used,
        fx_data_freshness=val.fx_data_freshness,
        stale_tickers=list(val.stale_tickers),
        warnings=list(val.warnings),
        valuation_status=val.valuation_status,
        holdings_count=len(p_model.holdings),
        version=p_model.version,
        updated_at=p_model.updated_at,
    )


def build_portfolio_response(
    p_model: PortfolioModel,
    fx_ccl: Decimal | float | None = None,
) -> PortfolioResponse:
    """Assembles a rich PortfolioResponse DTO from the single domain valuation service."""
    val = valuate_portfolio_model(p_model, fx_ccl_override=fx_ccl)
    cash_ars = coerce_finite_decimal(p_model.cash_balance_ars, "cash_balance_ars")
    cash_usd = coerce_finite_decimal(p_model.cash_balance_usd, "cash_balance_usd")

    holding_dtos = [
        _holding_model_to_response(h_model, hv)
        for h_model, hv in zip(p_model.holdings, val.holdings, strict=True)
    ]

    return PortfolioResponse(
        id=str(p_model.id),
        user_id=str(p_model.user_id),
        name=p_model.name,
        investor_profile=getattr(p_model, "investor_profile", "MODERATE"),
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
        total_market_value_ars=val.total_market_value_ars,
        total_market_value_usd=val.total_market_value_usd,
        total_cost_ars=val.total_cost_ars,
        unrealized_pnl_ars=val.unrealized_pnl_ars,
        unrealized_pnl_pct=val.unrealized_pnl_pct,
        subtotal_ars=val.subtotal_ars,
        subtotal_usd=val.subtotal_usd,
        fx_ccl_used=val.fx_ccl_used,
        fx_data_freshness=val.fx_data_freshness,
        stale_tickers=list(val.stale_tickers),
        warnings=list(val.warnings),
        valuation_status=val.valuation_status,
        holdings_count=len(holding_dtos),
        holdings=holding_dtos,
        version=p_model.version,
        updated_at=p_model.updated_at,
    )
