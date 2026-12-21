"""
Controlador REST para gestión de órdenes de negociación y su ciclo de vida FSM (Módulo 5.3 - Fase 2).
Implementa autorización RBAC estricta (require_trader_or_admin para mutaciones,
get_current_active_user para consultas), aislamiento anti-IDOR/BOLA sobre la cartera asociada
y liquidación contable atómica sobre saldos de caja y tenencias al ejecutar órdenes.
"""

import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import (
    get_current_active_user,
    get_db_session,
    require_trader_or_admin,
)
from app.domain.models.fx import Currency
from app.domain.models.order import (
    VALID_TRANSITIONS,
    OrderSide,
    OrderState,
    OrderType,
)
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.order_settlement import (
    USD_NATIVE_TICKERS,
    InsufficientCashError,
    InsufficientHoldingError,
    InvalidOrderError,
    resolve_settlement_currency,
    settle_order,
)
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.user import UserModel
from app.schemas.decimal_types import (
    MAX_EXACT_ABS,
    PositiveOrderShares,
    PositivePrice,
)
from app.schemas.envelope import BaseSchema
from app.schemas.user import UserRole
from app.services.portfolio_service import (
    ensure_asset,
    get_user_portfolio_or_404,
    retail_portfolio_scope,
)

router = APIRouter()

_TWO_DP = Decimal("0.01")
_ZERO = Decimal("0")
__all__ = ["USD_NATIVE_TICKERS", "router"]


class OrderCreateRequest(BaseSchema):
    """Esquema inmutable de entrada para creación de una orden de compra/venta sobre una cartera."""

    portfolio_id: str = Field(..., min_length=1, description="ID de la cartera propietaria")
    ticker: str = Field(..., min_length=1, max_length=30, description="Símbolo del activo")
    side: OrderSide = Field(..., description="Dirección de la orden: BUY o SELL")
    order_type: OrderType = Field(
        default=OrderType.MARKET, description="Tipo de orden: MARKET o LIMIT"
    )
    quantity: PositiveOrderShares = Field(..., description="Cantidad nominal entera a operar (> 0)")
    price: PositivePrice = Field(..., description="Precio límite o estimado de ejecución (> 0)")
    currency: Currency = Field(
        default=Currency.ARS,
        description="Moneda declarada por el cliente (ignorada: el servidor resuelve la moneda)",
    )
    justification: str | None = Field(
        default="Manual trade order", description="Motivo o justificación de la orden"
    )


class OrderTransitionRequest(BaseSchema):
    """Esquema inmutable de entrada para transición de estado en la FSM de una orden."""

    new_state: OrderState = Field(..., description="Nuevo estado objetivo en la FSM")
    reason: str | None = Field(default=None, description="Motivo de cancelación o rechazo")


class OrderCancelRequest(BaseSchema):
    """Esquema opcional para cancelación de una orden activa."""

    reason: str | None = Field(
        default="Cancelación manual por el operador", description="Motivo de cancelación"
    )


class OrderResponseDTO(BaseModel):
    """Respuesta serializada de una orden persistida."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    portfolio_id: str
    ticker: str
    side: str
    currency: str = "ARS"
    estimated_shares: int
    price_used: Decimal
    delta_amount: Decimal
    status: str
    justification: str
    created_at: datetime


def _is_admin_user(user: UserModel) -> bool:
    role_val = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    return role_val == UserRole.ADMIN.value


async def _settle_order_on_portfolio(
    order_model: RebalanceOrderModel,
    current_user: UserModel,
    db: AsyncSession,
) -> None:
    """
    Aplica el impacto contable de una orden ejecutada (BUY o SELL) sobre la caja
    (ARS o USD) y las posiciones (HoldingModel) del portafolio propietario,
    incluyendo aranceles BYMA/CNV (Broker 0.50% + IVA 21% + Derechos 0.10%) en Decimal exacto.
    """
    portfolio = await get_user_portfolio_or_404(order_model.portfolio_id, current_user, db)
    ticker = (order_model.ticker or "").strip().upper()
    shares = int(order_model.estimated_shares)
    price = coerce_finite_decimal(order_model.price_used, "price_used")
    side = str(order_model.side).upper()
    order_currency = str(order_model.currency or "ARS").strip().upper()
    is_usd = order_currency == "USD"

    existing_holding: HoldingModel | None = None
    for h in portfolio.holdings:
        if (h.asset_ticker or "").strip().upper() == ticker:
            existing_holding = h
            break

    current_cash = coerce_finite_decimal(
        portfolio.cash_balance_usd if is_usd else portfolio.cash_balance_ars,
        "cash_balance",
    )
    held_qty = (
        coerce_finite_decimal(existing_holding.quantity, "quantity")
        if existing_holding is not None
        else _ZERO
    )
    held_avg = (
        coerce_finite_decimal(existing_holding.average_buy_price, "average_buy_price")
        if existing_holding is not None
        else _ZERO
    )

    try:
        settlement = settle_order(
            side=side,
            quantity=shares,
            price=price,
            cash=current_cash,
            held_quantity=held_qty,
            held_average_price=held_avg,
        )
    except (InsufficientCashError, InsufficientHoldingError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except InvalidOrderError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    if is_usd:
        portfolio.cash_balance_usd = settlement.new_cash
    else:
        portfolio.cash_balance_ars = settlement.new_cash

    if side == OrderSide.BUY.value:
        if existing_holding is not None:
            existing_holding.average_buy_price = settlement.new_average_price
            existing_holding.quantity = settlement.new_quantity
            existing_holding.current_price = price
        else:
            asset = await ensure_asset(
                db=db,
                ticker=ticker,
                currency="USD" if is_usd else "ARS",
                market="BYMA",
            )
            new_holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=asset.ticker,
                quantity=settlement.new_quantity,
                average_buy_price=settlement.new_average_price,
                current_price=price,
            )
            db.add(new_holding)

    elif side == OrderSide.SELL.value and existing_holding is not None:
        if settlement.new_quantity == _ZERO:
            await db.delete(existing_holding)
        else:
            existing_holding.quantity = settlement.new_quantity
            existing_holding.current_price = price


@router.get("", response_model=list[OrderResponseDTO], status_code=status.HTTP_200_OK)
async def list_orders(
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    portfolio_id: str | None = Query(default=None, description="Filtrar órdenes por ID de cartera"),
) -> list[OrderResponseDTO]:
    """
    Lista las órdenes asociadas a las carteras del usuario autenticado (o todas si es ADMIN).
    Si se especifica portfolio_id, verifica que la cartera pertenezca al usuario o que sea ADMIN.
    """
    if portfolio_id is not None:
        portfolio = await get_user_portfolio_or_404(portfolio_id, current_user, db)
        stmt = (
            select(RebalanceOrderModel)
            .where(RebalanceOrderModel.portfolio_id == portfolio.id)
            .order_by(RebalanceOrderModel.created_at.desc())
        )
    else:
        stmt = (
            select(RebalanceOrderModel)
            .join(PortfolioModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
            .where(retail_portfolio_scope())
        )
        if not _is_admin_user(current_user):
            stmt = stmt.where(PortfolioModel.user_id == str(current_user.id))
        stmt = stmt.order_by(RebalanceOrderModel.created_at.desc())

    result = await db.execute(stmt)
    orders = result.scalars().all()
    return [OrderResponseDTO.model_validate(o) for o in orders]


@router.post("", response_model=OrderResponseDTO, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreateRequest,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponseDTO:
    """
    Crea y registra una nueva orden de mercado sobre una cartera existente.
    Exige rol TRADER o ADMIN y verifica propiedad estricta sobre portfolio_id (anti-IDOR/BOLA).
    """
    portfolio = await get_user_portfolio_or_404(payload.portfolio_id, current_user, db)

    normalized_ticker = payload.ticker.strip().upper()
    if not normalized_ticker:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="El ticker no puede estar vacío.",
        )

    asset_currency: str | None = None
    for h in portfolio.holdings:
        if (h.asset_ticker or "").strip().upper() == normalized_ticker and h.asset is not None:
            asset_currency = h.asset.currency
            break
    if asset_currency is None:
        asset_currency = await db.scalar(
            select(AssetModel.currency).where(AssetModel.ticker == normalized_ticker)
        )

    settlement_currency = resolve_settlement_currency(normalized_ticker, asset_currency)
    gross_delta = (Decimal(payload.quantity) * payload.price).quantize(
        _TWO_DP, rounding=ROUND_HALF_UP
    )
    if gross_delta >= MAX_EXACT_ABS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"El monto calculado de la orden ({gross_delta}) excede el límite permitido (< {MAX_EXACT_ABS}).",
        )
    delta_amt = -gross_delta if payload.side == OrderSide.SELL else gross_delta

    order_model = RebalanceOrderModel(
        id=str(uuid.uuid4()),
        portfolio_id=str(portfolio.id),
        ticker=normalized_ticker,
        side=payload.side.value,
        currency=settlement_currency,
        current_weight=_ZERO,
        target_weight=_ZERO,
        delta_amount=delta_amt,
        estimated_shares=payload.quantity,
        price_used=payload.price,
        status=OrderState.CREATED.value,
        justification=payload.justification or "Manual trade order",
    )
    db.add(order_model)
    await db.flush()
    await db.refresh(order_model)

    return OrderResponseDTO.model_validate(order_model)


@router.get("/{order_id}", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def get_order(
    order_id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponseDTO:
    """
    Recupera el detalle de una orden específica verificando que la cartera asociada
    pertenezca al usuario autenticado (o que sea ADMIN).
    """
    stmt = (
        select(RebalanceOrderModel)
        .join(PortfolioModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
        .where(RebalanceOrderModel.id == str(order_id), retail_portfolio_scope())
        .options(selectinload(RebalanceOrderModel.portfolio))
    )
    result = await db.execute(stmt)
    order_model = result.scalar_one_or_none()

    if order_model is None or order_model.portfolio is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if not _is_admin_user(current_user) and str(order_model.portfolio.user_id) != str(
        current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    return OrderResponseDTO.model_validate(order_model)


@router.patch("/{order_id}", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def transition_order_state(
    order_id: str,
    payload: OrderTransitionRequest,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponseDTO:
    """
    Ejecuta una transición de estado gobernada por la FSM de órdenes.
    Exige rol TRADER o ADMIN y valida propiedad de la cartera asociada.
    """
    stmt = (
        select(RebalanceOrderModel)
        .join(PortfolioModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
        .where(RebalanceOrderModel.id == str(order_id), retail_portfolio_scope())
        .options(selectinload(RebalanceOrderModel.portfolio))
    )
    result = await db.execute(stmt)
    order_model = result.scalar_one_or_none()

    if order_model is None or order_model.portfolio is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if not _is_admin_user(current_user) and str(order_model.portfolio.user_id) != str(
        current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    previous_status = str(order_model.status).upper()
    if previous_status in {"EXECUTED", OrderState.FILLED.value}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"La orden '{order_model.id}' ya fue ejecutada "
                f"(estado terminal '{previous_status}') y no admite transiciones."
            ),
        )

    if previous_status == "FAILED":
        allowed_targets: set[OrderState] = set()
        current_label = previous_status
    else:
        try:
            current_state = OrderState(previous_status)
        except ValueError:
            current_state = OrderState.CREATED
        allowed_targets = VALID_TRANSITIONS.get(current_state, set())
        current_label = current_state.value

    if payload.new_state not in allowed_targets:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Transición de estado inválida para orden {order_model.id}: "
                f"{current_label} -> {payload.new_state.value}. "
                f"Permitidos: {[s.value for s in allowed_targets]}"
            ),
        )

    if payload.new_state == OrderState.FILLED:
        await _settle_order_on_portfolio(order_model, current_user, db)

    order_model.status = payload.new_state.value
    if payload.reason and payload.new_state in {OrderState.CANCELLED, OrderState.REJECTED}:
        order_model.justification = f"{order_model.justification} | {payload.reason}"

    await db.flush()
    await db.refresh(order_model)

    return OrderResponseDTO.model_validate(order_model)


@router.post("/{order_id}/execute", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def execute_order(
    order_id: str,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> OrderResponseDTO:
    """
    Liquida y ejecuta de forma asistida una orden en estado PENDING, CREATED, VALIDATED o ROUTED:
    avanza su ciclo de vida FSM hasta EXECUTED e impacta contablemente los saldos de caja
    (ARS/USD) y las tenencias (HoldingModel) del portafolio.
    """
    stmt = (
        select(RebalanceOrderModel)
        .join(PortfolioModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
        .where(RebalanceOrderModel.id == str(order_id), retail_portfolio_scope())
        .options(selectinload(RebalanceOrderModel.portfolio))
    )
    result = await db.execute(stmt)
    order_model = result.scalar_one_or_none()

    if order_model is None or order_model.portfolio is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if not _is_admin_user(current_user) and str(order_model.portfolio.user_id) != str(
        current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    current_status = str(order_model.status).upper()
    if current_status in {"EXECUTED", OrderState.FILLED.value}:
        return OrderResponseDTO.model_validate(order_model)

    if current_status in {OrderState.CANCELLED.value, OrderState.REJECTED.value, "FAILED"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No se puede ejecutar una orden en estado terminal '{current_status}'.",
        )

    await _settle_order_on_portfolio(order_model, current_user, db)
    order_model.status = "EXECUTED"

    await db.flush()
    await db.refresh(order_model)
    return OrderResponseDTO.model_validate(order_model)


@router.post("/{order_id}/cancel", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def cancel_order(
    order_id: str,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: OrderCancelRequest | None = None,
) -> OrderResponseDTO:
    """
    Cancela una orden en estado PENDING, CREATED, VALIDATED o ROUTED,
    transicionando su estado FSM a CANCELLED sin afectar saldos de caja.
    """
    stmt = (
        select(RebalanceOrderModel)
        .join(PortfolioModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
        .where(RebalanceOrderModel.id == str(order_id), retail_portfolio_scope())
        .options(selectinload(RebalanceOrderModel.portfolio))
    )
    result = await db.execute(stmt)
    order_model = result.scalar_one_or_none()

    if order_model is None or order_model.portfolio is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    if not _is_admin_user(current_user) and str(order_model.portfolio.user_id) != str(
        current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    current_status = str(order_model.status).upper()
    if current_status in {"EXECUTED", OrderState.FILLED.value}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se puede cancelar una orden que ya ha sido ejecutada y liquidada.",
        )

    order_model.status = OrderState.CANCELLED.value
    if payload and payload.reason:
        order_model.justification = f"{order_model.justification} | Cancelada: {payload.reason}"

    await db.flush()
    await db.refresh(order_model)
    return OrderResponseDTO.model_validate(order_model)
