from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import (
    get_current_active_user,
    get_db_session,
    require_trader_or_admin,
)
from app.domain.models.fx import Currency
from app.domain.services.cash_movement import CashLimitExceededError, apply_cash_movement
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.order_settlement import InsufficientCashError
from app.models.cash_movement import CashMovementModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.portfolio import (
    CashMovementCreate,
    PortfolioCreate,
    PortfolioListItemResponse,
    PortfolioResponse,
    PortfolioUpdate,
)
from app.schemas.user import UserRole
from app.services.portfolio_service import (
    build_portfolio_response,
    ensure_asset,
    get_user_portfolio_or_404,
    retail_portfolio_scope,
)

router = APIRouter()

_DEFAULT_FX_CCL = Decimal("1300")
_ONE = Decimal("1")
_TWO_DP = Decimal("0.01")


@router.get("", response_model=list[PortfolioListItemResponse])
async def list_portfolios(
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[PortfolioListItemResponse]:
    """
    Retrieves investment portfolios belonging to the current authenticated user.
    Users with UserRole.ADMIN have cross-tenant visibility across all portfolios.
    """
    role_val = (
        current_user.role.value
        if isinstance(current_user.role, UserRole)
        else str(current_user.role)
    )
    stmt = (
        select(PortfolioModel)
        .where(retail_portfolio_scope())
        .options(selectinload(PortfolioModel.holdings).selectinload(HoldingModel.asset))
    )
    if role_val != UserRole.ADMIN.value:
        stmt = stmt.where(PortfolioModel.user_id == str(current_user.id))

    stmt = stmt.order_by(PortfolioModel.updated_at.desc())
    result = await db.execute(stmt)
    portfolios = result.scalars().all()

    items = []
    for p in portfolios:
        cash_ars = coerce_finite_decimal(p.cash_balance_ars, "cash_balance_ars")
        cash_usd = coerce_finite_decimal(p.cash_balance_usd, "cash_balance_usd")
        total_ars = cash_ars + (cash_usd * _DEFAULT_FX_CCL)
        for h in p.holdings:
            qty = coerce_finite_decimal(h.quantity, "quantity")
            curr_price = coerce_finite_decimal(h.current_price, "current_price")
            mult = _DEFAULT_FX_CCL if (h.asset and h.asset.currency == "USD") else _ONE
            total_ars += qty * curr_price * mult

        items.append(
            PortfolioListItemResponse(
                id=str(p.id),
                user_id=str(p.user_id),
                name=p.name,
                investor_profile=getattr(p, "investor_profile", "MODERATE"),
                cash_balance_ars=cash_ars,
                cash_balance_usd=cash_usd,
                total_market_value_ars=total_ars.quantize(_TWO_DP, rounding=ROUND_HALF_UP),
                holdings_count=len(p.holdings),
                updated_at=p.updated_at,
            )
        )
    return items


@router.post("", response_model=PortfolioResponse, status_code=status.HTTP_201_CREATED)
async def create_portfolio(
    payload: PortfolioCreate,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PortfolioResponse:
    """
    Creates a new investment portfolio with optional initial holdings.
    Enforces RBAC (TRADER or ADMIN) and strictly binds user_id from the authenticated token.
    """
    new_portfolio = PortfolioModel(
        user_id=str(current_user.id),
        name=payload.name,
        investor_profile=payload.investor_profile.upper()
        if payload.investor_profile
        else "MODERATE",
        cash_balance_ars=payload.cash_balance_ars,
        cash_balance_usd=payload.cash_balance_usd,
    )
    db.add(new_portfolio)
    await db.flush()

    if payload.holdings:
        for item in payload.holdings:
            asset = await ensure_asset(
                db=db,
                ticker=item.ticker,
                asset_type=item.asset_type,
                currency=item.currency,
                market=item.market or "BYMA",
                sector=item.sector or "OTHER",
            )
            holding = HoldingModel(
                portfolio_id=new_portfolio.id,
                asset_ticker=asset.ticker,
                quantity=item.quantity,
                average_buy_price=item.average_buy_price,
                current_price=item.current_price,
            )
            db.add(holding)

        await db.flush()

    # Re-fetch with eager loaded relationships
    portfolio = await get_user_portfolio_or_404(new_portfolio.id, current_user, db)
    return build_portfolio_response(portfolio)


@router.get("/{id}", response_model=PortfolioResponse)
async def get_portfolio(
    id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PortfolioResponse:
    """
    Retrieves full details, positions and market valuations of a specific portfolio.
    Enforces anti-IDOR/BOLA tenant isolation (returns 404 if owned by another user, unless ADMIN).
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db)
    return build_portfolio_response(portfolio)


@router.patch("/{id}", response_model=PortfolioResponse)
@router.put("/{id}", response_model=PortfolioResponse)
async def update_portfolio(
    id: str,
    payload: PortfolioUpdate,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> PortfolioResponse:
    """
    Updates portfolio metadata, investor profile or cash balances.
    Enforces RBAC (TRADER or ADMIN) and tenant ownership isolation.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    if payload.name is not None:
        portfolio.name = payload.name
    if payload.investor_profile is not None:
        portfolio.investor_profile = payload.investor_profile.upper()
    if payload.cash_balance_ars is not None:
        portfolio.cash_balance_ars = payload.cash_balance_ars
    if payload.cash_balance_usd is not None:
        portfolio.cash_balance_usd = payload.cash_balance_usd

    await db.flush()
    portfolio = await get_user_portfolio_or_404(id, current_user, db)
    return build_portfolio_response(portfolio)


@router.post("/{id}/cash-movements", response_model=PortfolioResponse)
async def create_cash_movement(
    id: str,
    payload: CashMovementCreate,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    idempotency_key: Annotated[
        str, Header(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
) -> PortfolioResponse:
    """
    Applies a deposit or withdrawal to the current balance of one currency.
    Enforces RBAC (TRADER or ADMIN) and tenant ownership isolation.

    Returns 409 when a withdrawal exceeds the cash. Repeating a request with the same
    Idempotency-Key returns the current portfolio without moving cash again; reusing the key
    for a different movement returns 422.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    # Read under the portfolio lock, so a concurrent duplicate sees the movement it repeats.
    previous = (
        await db.execute(
            select(CashMovementModel).where(
                CashMovementModel.portfolio_id == portfolio.id,
                CashMovementModel.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if previous is not None:
        if (previous.currency, previous.direction, previous.amount) != (
            payload.currency.value,
            payload.direction.value,
            payload.amount,
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="La Idempotency-Key ya se usó para otro movimiento de caja.",
            )
        return build_portfolio_response(portfolio)

    cash_field = "cash_balance_usd" if payload.currency is Currency.USD else "cash_balance_ars"
    current_cash = coerce_finite_decimal(getattr(portfolio, cash_field), cash_field)
    try:
        new_cash = apply_cash_movement(payload.direction, payload.amount, current_cash)
    except InsufficientCashError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CashLimitExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    setattr(portfolio, cash_field, new_cash)
    db.add(
        CashMovementModel(
            portfolio_id=portfolio.id,
            idempotency_key=idempotency_key,
            currency=payload.currency.value,
            direction=payload.direction.value,
            amount=payload.amount,
        )
    )
    await db.flush()
    return build_portfolio_response(portfolio)


@router.delete("/{id}", status_code=status.HTTP_200_OK)
async def delete_portfolio(
    id: str,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """
    Deletes an investment portfolio and all associated holdings and audit snapshots.
    Enforces RBAC (TRADER or ADMIN) and tenant ownership isolation.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    await db.delete(portfolio)
    return {
        "status": "deleted",
        "portfolio_id": id,
        "message": f"Portafolio '{portfolio.name}' eliminado exitosamente.",
    }
