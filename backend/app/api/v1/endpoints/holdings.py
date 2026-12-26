from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db_session, require_trader_or_admin
from app.models.holding import HoldingModel
from app.models.user import UserModel
from app.schemas.portfolio import HoldingResponse, HoldingUpsert
from app.services.portfolio_service import (
    build_portfolio_response,
    ensure_asset,
    get_user_portfolio_or_404,
)

router = APIRouter()


@router.post("/{id}/holdings", response_model=HoldingResponse, status_code=status.HTTP_201_CREATED)
async def add_or_update_holding(
    id: str,
    payload: HoldingUpsert,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> HoldingResponse:
    """
    Adds a new holding or updates an existing position within the specified portfolio.
    Manual prices are received in the asset's canonical quote unit (c/100 VN for fixed income),
    which clears any prior ``price_scale_unverified`` mark.
    Enforces RBAC (TRADER or ADMIN), optimistic version control (OBS-G1-08a), and
    anti-IDOR/BOLA tenant isolation.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    normalized_ticker = payload.ticker.strip().upper()
    expected_version = payload.expected_version

    stmt = select(HoldingModel).where(
        HoldingModel.portfolio_id == portfolio.id,
        HoldingModel.asset_ticker == normalized_ticker,
    )
    result = await db.execute(stmt)
    holding = result.scalar_one_or_none()

    if holding is None and expected_version is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"La posición '{normalized_ticker}' ya no existe en la cartera "
                f"(se esperaba versión {expected_version})."
            ),
        )
    if holding is not None and expected_version is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"La posición '{normalized_ticker}' ya existe (versión {holding.version}). "
                "Envíe expected_version para actualizarla sin pisar cambios concurrentes."
            ),
        )
    if holding is not None and expected_version != holding.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Conflicto de versión en '{normalized_ticker}': esperada {expected_version}, "
                f"actual {holding.version}. Recargue la cartera antes de reintentar."
            ),
        )

    asset = await ensure_asset(
        db=db,
        ticker=normalized_ticker,
        asset_type=payload.asset_type,
        currency=payload.currency,
        market=payload.market or "BYMA",
        sector=payload.sector or "OTHER",
        strict_unknown=True,
    )

    if holding:
        holding.quantity = payload.quantity
        holding.average_buy_price = payload.average_buy_price
        holding.current_price = payload.current_price
        holding.price_scale_unverified = False
        holding.price_observed_at = None
        holding.version += 1
    else:
        holding = HoldingModel(
            portfolio_id=portfolio.id,
            asset_ticker=asset.ticker,
            quantity=payload.quantity,
            average_buy_price=payload.average_buy_price,
            current_price=payload.current_price,
            price_scale_unverified=False,
            price_observed_at=None,
            version=1,
        )
        holding.asset = asset
        portfolio.holdings.append(holding)
        db.add(holding)

    portfolio.version += 1
    await db.flush()
    await db.refresh(holding)

    portfolio_dto = build_portfolio_response(portfolio)
    for h_dto in portfolio_dto.holdings:
        if h_dto.id == holding.id:
            return h_dto

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="No se pudo recuperar la posición recién guardada.",
    )


@router.delete("/{id}/holdings/{holding_id}", status_code=status.HTTP_200_OK)
async def delete_holding(
    id: str,
    holding_id: int,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> dict:
    """
    Removes a holding from the portfolio.
    Enforces RBAC (TRADER or ADMIN) and anti-IDOR/BOLA tenant isolation.
    """
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)

    stmt = select(HoldingModel).where(
        HoldingModel.id == holding_id,
        HoldingModel.portfolio_id == portfolio.id,
    )
    result = await db.execute(stmt)
    holding = result.scalar_one_or_none()

    if not holding:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Posición con id {holding_id} no encontrada en este portafolio.",
        )

    await db.delete(holding)
    portfolio.version += 1
    return {
        "status": "deleted",
        "holding_id": holding_id,
        "portfolio_id": id,
        "message": "Posición eliminada exitosamente.",
    }
