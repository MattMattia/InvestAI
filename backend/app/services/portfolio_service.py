import uuid
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.models.asset import Asset, AssetType, Currency, Sector
from app.domain.models.portfolio import Holding, InvestorProfile, Portfolio
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.portfolio import AssetResponse, HoldingResponse, PortfolioResponse
from app.schemas.user import UserRole

_TWO_DP = Decimal("0.01")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")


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


async def ensure_asset(
    db: AsyncSession,
    ticker: str,
    asset_type: str | None = None,
    currency: str = "ARS",
    name: str | None = None,
    sector: str = "OTHER",
    market: str = "BYMA",
) -> AssetModel:
    """Finds an existing asset by ticker or inserts a new one."""
    t = ticker.strip().upper()
    stmt = select(AssetModel).where(AssetModel.ticker == t)
    result = await db.execute(stmt)
    asset = result.scalar_one_or_none()

    if not asset:
        inferred_type = asset_type or "CEDEAR"
        asset = AssetModel(
            ticker=t,
            name=name or t,
            asset_type=inferred_type,
            currency=currency.strip().upper(),
            sector=sector.strip().upper() if sector else "OTHER",
            market=market.strip().upper() if market else "BYMA",
        )
        db.add(asset)
        await db.flush()

    return asset


def orm_to_domain_portfolio(
    p_model: PortfolioModel,
    fx_ccl: Decimal | float = Decimal("1300"),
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
        try:
            at = AssetType(asset_model.asset_type) if asset_model else AssetType.CEDEAR
        except ValueError:
            at = AssetType.CEDEAR

        try:
            cur = Currency(asset_model.currency) if asset_model else Currency.ARS
        except ValueError:
            cur = Currency.ARS

        try:
            sec = Sector(asset_model.sector) if asset_model else Sector.OTHER
        except ValueError:
            sec = Sector.OTHER

        domain_asset = Asset(
            ticker=h.asset_ticker,
            name=asset_model.name if asset_model else h.asset_ticker,
            asset_type=at,
            currency=cur,
            sector=sec,
            country="AR",
            cedear_ratio=asset_model.cedear_ratio if asset_model else None,
            underlying_ticker=asset_model.underlying_ticker if asset_model else None,
        )

        domain_holdings.append(
            Holding(
                asset=domain_asset,
                quantity=h.quantity,
                average_buy_price=h.average_buy_price,
                current_price=h.current_price,
                currency=cur,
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


def build_portfolio_response(
    p_model: PortfolioModel,
    fx_ccl: Decimal | float = Decimal("1300"),
) -> PortfolioResponse:
    """Assembles a rich PortfolioResponse DTO with computed weights and valuations."""
    fx_dec = coerce_finite_decimal(fx_ccl, "fx_ccl")
    total_holdings_ars = _ZERO
    total_holdings_usd = _ZERO

    holding_dtos: list[HoldingResponse] = []
    holding_values_ars: list[Decimal] = []

    for h in p_model.holdings:
        qty = coerce_finite_decimal(h.quantity, "quantity")
        curr_price = coerce_finite_decimal(h.current_price, "current_price")
        avg_price = coerce_finite_decimal(h.average_buy_price, "average_buy_price")

        is_usd = (h.asset.currency == "USD") if h.asset else False
        if is_usd:
            val_ars = qty * curr_price * fx_dec
            val_usd = qty * curr_price
            cost_ars = qty * avg_price * fx_dec
        else:
            val_ars = qty * curr_price
            val_usd = (qty * curr_price) / fx_dec if fx_dec > _ZERO else _ZERO
            cost_ars = qty * avg_price

        total_holdings_ars += val_ars
        total_holdings_usd += val_usd
        holding_values_ars.append(val_ars)

        pnl = val_ars - cost_ars
        pnl_pct = (
            ((pnl / cost_ars) * _HUNDRED).quantize(_TWO_DP, rounding=ROUND_HALF_UP)
            if cost_ars > _ZERO
            else Decimal("0.00")
        )

        asset_dto = None
        if h.asset:
            asset_dto = AssetResponse(
                ticker=h.asset.ticker,
                name=h.asset.name,
                asset_type=h.asset.asset_type,
                currency=h.asset.currency,
                sector=h.asset.sector,
                market=h.asset.market,
                cedear_ratio=h.asset.cedear_ratio,
                underlying_ticker=h.asset.underlying_ticker,
            )

        holding_dtos.append(
            HoldingResponse(
                id=h.id,
                portfolio_id=h.portfolio_id,
                asset_ticker=h.asset_ticker,
                quantity=qty,
                average_buy_price=avg_price,
                current_price=curr_price,
                total_cost=cost_ars.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
                market_value=val_ars.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
                unrealized_pnl=pnl.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
                unrealized_pnl_pct=pnl_pct,
                asset=asset_dto,
            )
        )

    cash_ars = coerce_finite_decimal(p_model.cash_balance_ars, "cash_balance_ars")
    cash_usd = coerce_finite_decimal(p_model.cash_balance_usd, "cash_balance_usd")

    total_portfolio_ars = total_holdings_ars + cash_ars + (cash_usd * fx_dec)
    total_portfolio_usd = (
        total_holdings_usd + cash_usd + (cash_ars / fx_dec if fx_dec > _ZERO else _ZERO)
    )

    for i, h_dto in enumerate(holding_dtos):
        if total_portfolio_ars > _ZERO:
            h_dto.weight_pct = ((holding_values_ars[i] / total_portfolio_ars) * _HUNDRED).quantize(
                _TWO_DP, rounding=ROUND_HALF_UP
            )
        else:
            h_dto.weight_pct = Decimal("0.00")

    return PortfolioResponse(
        id=str(p_model.id),
        user_id=str(p_model.user_id),
        name=p_model.name,
        investor_profile=getattr(p_model, "investor_profile", "MODERATE"),
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
        total_market_value_ars=total_portfolio_ars.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
        total_market_value_usd=total_portfolio_usd.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
        holdings_count=len(holding_dtos),
        holdings=holding_dtos,
        updated_at=p_model.updated_at,
    )
