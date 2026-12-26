import uuid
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
from app.services.idempotency_service import (
    claim_idempotency_key,
    finalize_idempotency_record,
    hash_portfolio_create,
)
from app.services.portfolio_service import (
    build_portfolio_list_item,
    build_portfolio_response,
    ensure_asset,
    get_user_portfolio_or_404,
    retail_portfolio_scope,
)

router = APIRouter()


@router.get("", response_model=list[PortfolioListItemResponse])
async def list_portfolios(
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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

    return [build_portfolio_list_item(p) for p in portfolios]


@router.post("", response_model=PortfolioResponse, status_code=status.HTTP_201_CREATED)
async def create_portfolio(
    payload: PortfolioCreate,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    idempotency_key: Annotated[
        str | None, Header(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ] = None,
) -> PortfolioResponse:
    """
    Creates a new investment portfolio with optional initial holdings.
    Enforces RBAC (TRADER or ADMIN) and strictly binds user_id from the authenticated token.
    """
    claim_record_id: str | None = None
    if idempotency_key is not None:
        claim = await claim_idempotency_key(
            db,
            user_id=str(current_user.id),
            organization_id=None,
            scope="portfolios.create",
            idempotency_key=idempotency_key,
            request_hash=hash_portfolio_create(payload),
        )
        if claim.is_replay:
            return PortfolioResponse.model_validate(claim.replayed_payload)
        claim_record_id = claim.record_id

    # Ensure all referenced assets in alphabetical ticker order before creating rows (L-08c §2.2)
    assets_by_ticker = {}
    if payload.holdings:
        first_item_by_ticker = {}
        for item in payload.holdings:
            first_item_by_ticker.setdefault(item.ticker.strip().upper(), item)
        for ticker in sorted(first_item_by_ticker):
            item = first_item_by_ticker[ticker]
            assets_by_ticker[ticker] = await ensure_asset(
                db=db,
                ticker=item.ticker,
                asset_type=item.asset_type,
                currency=item.currency,
                market=item.market or "BYMA",
                sector=item.sector or "OTHER",
                strict_unknown=True,
            )

    new_portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(current_user.id),
        name=payload.name,
        investor_profile=payload.investor_profile.upper()
        if payload.investor_profile
        else "MODERATE",
        cash_balance_ars=payload.cash_balance_ars,
        cash_balance_usd=payload.cash_balance_usd,
    )
    db.add(new_portfolio)

    if payload.holdings:
        for item in payload.holdings:
            asset = assets_by_ticker[item.ticker.strip().upper()]
            holding = HoldingModel(
                portfolio_id=new_portfolio.id,
                asset_ticker=asset.ticker,
                quantity=item.quantity,
                average_buy_price=item.average_buy_price,
                current_price=item.current_price,
                price_observed_at=None,
            )
            db.add(holding)

    await db.flush()

    # Re-fetch with eager loaded relationships
    portfolio = await get_user_portfolio_or_404(new_portfolio.id, current_user, db)
    response_dto = build_portfolio_response(portfolio)

    if claim_record_id is not None:
        await finalize_idempotency_record(
            db,
            record_id=claim_record_id,
            status_code=status.HTTP_201_CREATED,
            payload=response_dto,
        )

    return response_dto


@router.get("/{id}", response_model=PortfolioResponse)
async def get_portfolio(
    id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> PortfolioResponse:
    """
    Updates portfolio metadata or investor profile.
    Cash balances mutate exclusively through POST /portfolios/{id}/cash-movements
    and atomic order settlements.
    Enforces RBAC (TRADER or ADMIN) and tenant ownership isolation.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    if payload.name is not None:
        portfolio.name = payload.name
    if payload.investor_profile is not None:
        portfolio.investor_profile = payload.investor_profile.upper()

    await db.flush()
    portfolio = await get_user_portfolio_or_404(id, current_user, db)
    return build_portfolio_response(portfolio)


@router.post("/{id}/cash-movements", response_model=PortfolioResponse)
async def create_cash_movement(
    id: str,
    payload: CashMovementCreate,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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
