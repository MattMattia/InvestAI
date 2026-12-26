"""
Controlador REST para gestión de órdenes de negociación y su ciclo de vida FSM (Módulo 5.3 - Fase 2).
Implementa autorización RBAC estricta (require_trader_or_admin para mutaciones,
get_current_active_user para consultas), aislamiento anti-IDOR/BOLA sobre la cartera asociada
y liquidación contable atómica sobre saldos de caja y tenencias al ejecutar órdenes.
"""

import math
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import (
    get_current_active_user,
    get_db_session,
    require_trader_or_admin,
)
from app.domain.models.asset import classify_byma_instrument, gross_amount
from app.domain.models.fx import Currency
from app.domain.models.order import (
    VALID_TRANSITIONS,
    OrderSide,
    OrderState,
    OrderType,
)
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.market_data_provider import ExecutionQuote, PublicMarket10YProvider
from app.domain.services.order_settlement import (
    USD_NATIVE_TICKERS,
    InsufficientCashError,
    InsufficientHoldingError,
    InvalidOrderError,
    LimitNotReachedError,
    resolve_execution_fill_price,
    resolve_settlement_currency,
    settle_order,
)
from app.domain.services.portfolio_valuation import detect_holding_scale_warning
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
from app.services.idempotency_service import (
    claim_idempotency_key,
    finalize_idempotency_record,
    hash_order_create,
)
from app.services.market_price_sync import _as_utc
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
    price: PositivePrice | None = Field(
        default=None,
        description="Precio límite (> 0 obligatorio en LIMIT; opcional e ignorado en MARKET)",
    )
    currency: Currency = Field(
        default=Currency.ARS,
        description="Moneda declarada por el cliente (ignorada: el servidor resuelve la moneda)",
    )
    justification: str | None = Field(
        default="Manual trade order", description="Motivo o justificación de la orden"
    )

    @model_validator(mode="after")
    def validate_price_for_order_type(self) -> "OrderCreateRequest":
        if self.order_type == OrderType.LIMIT and self.price is None:
            raise ValueError(
                "Una orden LIMIT requiere especificar un precio límite estrictamente positivo (> 0)."
            )
        return self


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
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    limit_price: Decimal | None = None
    estimated_shares: int
    price_used: Decimal
    delta_amount: Decimal
    status: str
    justification: str
    created_at: datetime


def _is_admin_user(user: UserModel) -> bool:
    role_val = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    return role_val == UserRole.ADMIN.value


async def _lock_order_or_404(
    order_id: str,
    current_user: UserModel,
    db: AsyncSession,
) -> tuple[RebalanceOrderModel, PortfolioModel]:
    """
    Lock an order for mutation and return it with its portfolio, both read under the lock.

    The lock order is fixed, portfolio row first and order row second, so writers of the same
    portfolio cannot deadlock. Callers must check the order status after this returns.
    """
    owner = (
        await db.execute(
            select(PortfolioModel.id, PortfolioModel.user_id)
            .join(RebalanceOrderModel, RebalanceOrderModel.portfolio_id == PortfolioModel.id)
            .where(RebalanceOrderModel.id == str(order_id), retail_portfolio_scope())
        )
    ).one_or_none()
    if owner is None or (
        not _is_admin_user(current_user) and str(owner.user_id) != str(current_user.id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    portfolio = await get_user_portfolio_or_404(owner.id, current_user, db, for_update=True)
    order_model = (
        await db.execute(
            select(RebalanceOrderModel)
            .where(
                RebalanceOrderModel.id == str(order_id),
                RebalanceOrderModel.portfolio_id == portfolio.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order_model is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )
    return order_model, portfolio


def _quote_in_currency(ticker: str, currency: str) -> ExecutionQuote:
    """Resolve the real quote; one in another currency counts as having no real price."""
    quote = PublicMarket10YProvider.resolve_execution_quote(ticker)
    if quote.currency not in (None, currency):
        return replace(quote, price=None)
    return quote


def _format_price(value: Decimal) -> str:
    """Show at least two decimals without the storage padding."""
    trimmed = value.normalize()
    exponent = trimmed.as_tuple().exponent
    decimals = max(2, -exponent) if isinstance(exponent, int) else 2
    return f"{trimmed:.{decimals}f}"


def _stale_quote_detail(ticker: str, quote: ExecutionQuote) -> str:
    ttl_s = int(quote.stale_after_seconds)
    age_s = math.ceil(quote.age_seconds) if quote.age_seconds is not None else ttl_s + 1
    return (
        f"Cotización real desactualizada para '{ticker}' ({age_s} s > {ttl_s} s). "
        "Reintente cuando se restablezca el proveedor."
    )


async def _settle_order_on_portfolio(
    order_model: RebalanceOrderModel,
    portfolio: PortfolioModel,
    db: AsyncSession,
) -> None:
    """
    Aplica el impacto contable de una orden ejecutada (BUY o SELL) sobre la caja
    (ARS o USD) y las posiciones (HoldingModel) del portafolio propietario,
    resolviendo el precio real vigente en el servidor y aplicando aranceles BYMA/CNV
    (Broker 0.50% + IVA 21% + Derechos 0.10%) en Decimal exacto.
    La cartera y la orden deben venir bloqueadas por `_lock_order_or_404`.
    """
    ticker = (order_model.ticker or "").strip().upper()
    shares = int(order_model.estimated_shares)
    side = str(order_model.side).upper()
    order_type = str(getattr(order_model, "order_type", None) or OrderType.MARKET.value).upper()
    order_currency = str(order_model.currency or "ARS").strip().upper()
    is_usd = order_currency == "USD"

    existing_holding: HoldingModel | None = None
    for h in portfolio.holdings:
        if (h.asset_ticker or "").strip().upper() == ticker:
            existing_holding = h
            break

    # Step (4): resolve asset metadata (price_unit, currency, price_observed_at) under lock.
    price_unit = classify_byma_instrument(ticker).price_unit
    asset_currency = order_currency
    asset_price_observed_at: datetime | None = None
    if existing_holding is not None and existing_holding.asset is not None:
        price_unit = existing_holding.asset.price_unit
        asset_currency = existing_holding.asset.currency
        asset_price_observed_at = existing_holding.asset.price_observed_at
    else:
        stored_asset = (
            await db.execute(
                select(
                    AssetModel.price_unit,
                    AssetModel.currency,
                    AssetModel.price_observed_at,
                ).where(AssetModel.ticker == ticker)
            )
        ).one_or_none()
        if stored_asset is not None:
            price_unit, asset_currency, asset_price_observed_at = stored_asset

    # An import may have corrected the asset currency after the order was created
    if resolve_settlement_currency(ticker, asset_currency) != order_currency:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"La moneda de '{ticker}' cambió después de crear la orden ({order_currency}). "
                "Cancele la orden y vuelva a cargarla."
            ),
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

    # Step (5): single in-memory read of real price, freshness, and trading session after locks.
    quote = _quote_in_currency(ticker, order_currency)

    # Rejection priority order:
    # 1. No real price
    if not quote.has_real_price or quote.price is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"No hay cotización real disponible para '{ticker}'. "
                "La operación requiere un precio de mercado verificado."
            ),
        )

    # 2. Doubtful price scale on existing holding
    if existing_holding is not None:
        scale_warning = detect_holding_scale_warning(
            ticker=ticker,
            currency=order_currency,
            average_buy_price=held_avg,
            effective_price=quote.price,
            price_scale_unverified=bool(getattr(existing_holding, "price_scale_unverified", False)),
        )
        if scale_warning is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"La posición de '{ticker}' tiene un precio de escala dudosa. "
                    "Corríjalo antes de operar."
                ),
            )

    # 3. Closed trading session (regardless of freshness)
    if not quote.market_open:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Mercado cerrado para '{ticker}'. "
                "La orden queda pendiente y puede ejecutarse cuando abra la rueda."
            ),
        )

    # 4. STALE real price during open session
    if not quote.is_fresh:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_stale_quote_detail(ticker, quote),
        )

    # 5. Open session without a price from the current session (market_time < open or None)
    if not quote.price_in_session:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Todavía no hay un precio de esta rueda para '{ticker}'. "
                "La orden queda pendiente; reintente más tarde."
            ),
        )

    # 6. Resolve MARKET or LIMIT fill price (LIMIT crossing check)
    raw_limit = getattr(order_model, "limit_price", None)
    limit_price_dec = (
        coerce_finite_decimal(raw_limit, "limit_price") if raw_limit is not None else None
    )
    try:
        fill_price = resolve_execution_fill_price(
            order_type=order_type,
            side=side,
            real_price=quote.price,
            limit_price=limit_price_dec,
        )
    except LimitNotReachedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"El precio de mercado actual de '{ticker}' ({_format_price(exc.real_price)}) "
                f"no alcanza el límite de la orden ({exc.side} @ {_format_price(exc.limit_price)})."
            ),
        ) from exc
    except InvalidOrderError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    # Step (6): deterministic Decimal settlement
    current_cash = coerce_finite_decimal(
        portfolio.cash_balance_usd if is_usd else portfolio.cash_balance_ars,
        "cash_balance",
    )

    try:
        settlement = settle_order(
            side=side,
            quantity=shares,
            price=fill_price,
            cash=current_cash,
            held_quantity=held_qty,
            held_average_price=held_avg,
            price_unit=price_unit,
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

    order_model.price_used = fill_price
    order_model.delta_amount = (
        -settlement.gross if side == OrderSide.SELL.value else settlement.gross
    )

    if is_usd:
        portfolio.cash_balance_usd = settlement.new_cash
    else:
        portfolio.cash_balance_ars = settlement.new_cash

    quote_obs = _as_utc(quote.observed_at)
    asset_obs = _as_utc(asset_price_observed_at)
    holding_obs = (
        _as_utc(existing_holding.price_observed_at) if existing_holding is not None else None
    )

    def _can_advance_market_price(
        q_obs: datetime | None, h_obs: datetime | None, a_obs: datetime | None
    ) -> bool:
        if q_obs is None:
            return False
        if h_obs is not None and q_obs < h_obs:
            return False
        if a_obs is not None and q_obs < a_obs:
            return False
        return True

    if side == OrderSide.BUY.value:
        if existing_holding is not None:
            existing_holding.average_buy_price = settlement.new_average_price
            existing_holding.quantity = settlement.new_quantity
            if _can_advance_market_price(quote_obs, holding_obs, asset_obs):
                existing_holding.current_price = fill_price
                existing_holding.price_observed_at = quote_obs
            existing_holding.version += 1
        else:
            asset = await ensure_asset(
                db=db,
                ticker=ticker,
                currency="USD" if is_usd else "ARS",
                market="BYMA",
            )
            ensured_asset_obs = _as_utc(asset.price_observed_at)
            new_obs = (
                quote_obs if _can_advance_market_price(quote_obs, None, ensured_asset_obs) else None
            )
            new_holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=asset.ticker,
                quantity=settlement.new_quantity,
                average_buy_price=settlement.new_average_price,
                current_price=fill_price,
                price_observed_at=new_obs,
                version=1,
            )
            db.add(new_holding)
        portfolio.version += 1

    elif side == OrderSide.SELL.value and existing_holding is not None:
        if settlement.new_quantity == _ZERO:
            await db.delete(existing_holding)
        else:
            existing_holding.quantity = settlement.new_quantity
            if _can_advance_market_price(quote_obs, holding_obs, asset_obs):
                existing_holding.current_price = fill_price
                existing_holding.price_observed_at = quote_obs
            existing_holding.version += 1
        portfolio.version += 1


@router.get("", response_model=list[OrderResponseDTO], status_code=status.HTTP_200_OK)
async def list_orders(
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    idempotency_key: Annotated[
        str | None, Header(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ] = None,
) -> OrderResponseDTO:
    """
    Crea y registra una nueva orden de mercado sobre una cartera existente.
    Exige rol TRADER o ADMIN y verifica propiedad estricta sobre portfolio_id (anti-IDOR/BOLA).
    """
    await PublicMarket10YProvider.sync_shared_state_if_stale()
    portfolio = await get_user_portfolio_or_404(
        payload.portfolio_id, current_user, db, for_update=True
    )

    claim_record_id: str | None = None
    if idempotency_key is not None:
        claim = await claim_idempotency_key(
            db,
            user_id=str(current_user.id),
            organization_id=portfolio.organization_id,
            scope="orders.create",
            idempotency_key=idempotency_key,
            request_hash=hash_order_create(payload),
        )
        if claim.is_replay:
            return OrderResponseDTO.model_validate(claim.replayed_payload)
        claim_record_id = claim.record_id

    normalized_ticker = payload.ticker.strip().upper()
    if not normalized_ticker:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="El ticker no puede estar vacío.",
        )

    asset_currency: str | None = None
    price_unit: int | None = None
    for h in portfolio.holdings:
        if (h.asset_ticker or "").strip().upper() == normalized_ticker and h.asset is not None:
            asset_currency = h.asset.currency
            price_unit = getattr(h.asset, "price_unit", 1)
            break
    if asset_currency is None:
        row = (
            await db.execute(
                select(AssetModel.currency, AssetModel.price_unit).where(
                    AssetModel.ticker == normalized_ticker
                )
            )
        ).one_or_none()
        if row is not None:
            asset_currency = row[0]
            price_unit = int(row[1]) if row[1] in (1, 100) else 1

    if price_unit is None:
        price_unit = classify_byma_instrument(normalized_ticker).price_unit

    settlement_currency = resolve_settlement_currency(normalized_ticker, asset_currency)

    if payload.order_type == OrderType.MARKET:
        quote = _quote_in_currency(normalized_ticker, settlement_currency)
        if not quote.has_real_price or quote.price is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"No hay cotización real disponible para '{normalized_ticker}'. "
                    "La operación requiere un precio de mercado verificado."
                ),
            )
        if quote.market_open and not quote.is_fresh:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_stale_quote_detail(normalized_ticker, quote),
            )
        effective_price = quote.price
        limit_price_val: Decimal | None = None
    else:
        assert payload.price is not None
        effective_price = payload.price
        limit_price_val = payload.price

    gross_delta = gross_amount(payload.quantity, effective_price, price_unit).quantize(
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
        order_type=payload.order_type.value,
        limit_price=limit_price_val,
        current_weight=_ZERO,
        target_weight=_ZERO,
        delta_amount=delta_amt,
        estimated_shares=payload.quantity,
        price_used=effective_price,
        status=OrderState.CREATED.value,
        justification=payload.justification or "Manual trade order",
    )
    db.add(order_model)
    await db.flush()
    await db.refresh(order_model)

    response_dto = OrderResponseDTO.model_validate(order_model)
    if claim_record_id is not None:
        await finalize_idempotency_record(
            db,
            record_id=claim_record_id,
            status_code=status.HTTP_201_CREATED,
            payload=response_dto,
        )

    return response_dto


@router.get("/{order_id}", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def get_order(
    order_id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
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
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> OrderResponseDTO:
    """
    Ejecuta una transición de estado gobernada por la FSM de órdenes.
    Exige rol TRADER o ADMIN y valida propiedad de la cartera asociada.
    """
    if payload.new_state == OrderState.FILLED:
        await PublicMarket10YProvider.sync_shared_state_if_stale()

    order_model, portfolio = await _lock_order_or_404(order_id, current_user, db)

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
        await _settle_order_on_portfolio(order_model, portfolio, db)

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
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> OrderResponseDTO:
    """
    Liquida y ejecuta de forma asistida una orden en estado PENDING, CREATED, VALIDATED o ROUTED:
    avanza su ciclo de vida FSM hasta EXECUTED e impacta contablemente los saldos de caja
    (ARS/USD) y las tenencias (HoldingModel) del portafolio.
    """
    await PublicMarket10YProvider.sync_shared_state_if_stale()
    order_model, portfolio = await _lock_order_or_404(order_id, current_user, db)

    current_status = str(order_model.status).upper()
    if current_status in {"EXECUTED", OrderState.FILLED.value}:
        return OrderResponseDTO.model_validate(order_model)

    if current_status in {OrderState.CANCELLED.value, OrderState.REJECTED.value, "FAILED"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No se puede ejecutar una orden en estado terminal '{current_status}'.",
        )

    await _settle_order_on_portfolio(order_model, portfolio, db)
    order_model.status = "EXECUTED"

    await db.flush()
    await db.refresh(order_model)
    return OrderResponseDTO.model_validate(order_model)


@router.post("/{order_id}/cancel", response_model=OrderResponseDTO, status_code=status.HTTP_200_OK)
async def cancel_order(
    order_id: str,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    payload: OrderCancelRequest | None = None,
) -> OrderResponseDTO:
    """
    Cancela una orden en estado PENDING, CREATED, VALIDATED o ROUTED,
    transicionando su estado FSM a CANCELLED sin afectar saldos de caja.
    """
    order_model, _ = await _lock_order_or_404(order_id, current_user, db)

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
