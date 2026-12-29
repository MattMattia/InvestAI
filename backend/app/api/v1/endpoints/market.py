"""
Controlador REST para Datos de Mercado e Ingesta en Vivo (Módulo 6 - Fase 4).
Implementa contratos estrictos con el Universal Envelope (APIResponse / APIErrorResponse),
validaciones defensivas de entrada (regex de tickers, consistencia cronológica, ratios positivos)
y endpoints de cotizaciones, series OHLCV históricas y tipos de cambio implícitos (MEP / CCL).
"""

import logging
import re
import uuid
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_market_service,
    get_optional_active_user,
    optional_oauth2_scheme,
    require_admin,
    require_trader_or_admin,
    resolve_active_user,
)
from app.api.middleware.trace import get_current_request_id
from app.core.metrics import default_metrics
from app.domain.models.asset import (
    classify_byma_instrument,
    normalize_sector,
)
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.fx_calculator import (
    FXCalculatorError,
    calculate_ccl_rate,
    calculate_mep_rate,
)
from app.domain.services.market_connector import (
    RateLimitExceededError,
    SecuritySSRFViolationError,
    TickerNotFoundError,
)
from app.domain.services.market_data_provider import (
    BYMA_CURATED_UNIVERSE_MAP,
    CALIBRATED_10Y_METRICS_CATALOG,
    PublicMarket10YProvider,
)
from app.domain.services.market_history_service import MarketHistoryService
from app.domain.services.session_manager import MultiCalendarSessionManager
from app.models.asset import AssetModel
from app.models.user import UserModel
from app.schemas.envelope import (
    APIErrorResponse,
    APIResponse,
    ErrorDetail,
    ResponseMeta,
    SubErrorDetail,
)
from app.schemas.market_data import (
    AssetFundamentalQuantMetricsDTO,
    CedearGapsResponseDTO,
    CedearOvernightGapDTO,
    FXRateDTO,
    MarketDataFreshnessDTO,
    MarketQuoteDTO,
    MarketSessionSummaryDTO,
    MarketSyncMetricsResponseDTO,
    Timeframe,
)

router = APIRouter()
logger = logging.getLogger("investai.market")

# Identity fields always come from the calibrated catalog: a stored payload may carry text
# taken from another user's uploaded statement.
_IDENTITY_FIELDS = frozenset(
    {
        "ticker",
        "name",
        "asset_type",
        "currency",
        "sector",
        "cedear_ratio",
        "adr_ratio",
        "underlying_ticker",
        "yahoo_symbol",
        "adr_symbol",
    }
)
# Stored payloads also hold keys outside the DTO contract (e.g. current_price)
_OVERLAY_FIELDS = frozenset(AssetFundamentalQuantMetricsDTO.model_fields) - _IDENTITY_FIELDS
# A stored payload labels the response only when it carries the whole metric set
_REQUIRED_METRIC_FIELDS = (
    frozenset(
        name
        for name, field in AssetFundamentalQuantMetricsDTO.model_fields.items()
        if field.is_required()
    )
    - _IDENTITY_FIELDS
)
_PROVENANCE_FIELDS = frozenset({"data_source", "updated_at"})

# Chart timeframes of the live history mode; each one is a provider cache key
_LIVE_TIMEFRAMES = frozenset({"1D", "1W", "1M", "1Y"})

# Patrón regex canónico para símbolos / tickers financieros institucionales
TICKER_REGEX = re.compile(r"^[A-Z0-9.\-]+$")


def _build_meta() -> ResponseMeta:
    """Genera ResponseMeta con correlación de solicitud HTTP actual."""
    req_id = get_current_request_id() or str(uuid.uuid4())
    return ResponseMeta(request_id=req_id)


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: list[SubErrorDetail] | None = None,
) -> JSONResponse:
    """Construye una respuesta JSON estandarizada con APIErrorResponse."""
    payload = APIErrorResponse(
        success=False,
        error=ErrorDetail(
            code=code,
            message=message,
            details=details or [],
        ),
        meta=_build_meta(),
    )
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
    )


@router.get(
    "/live-quotes",
    response_model=APIResponse[dict[str, Any]],
    status_code=status.HTTP_200_OK,
    summary="Obtener cotizaciones en vivo del universo BYMA (solo lectura)",
    description=(
        "Cotizaciones multi-fuente en tiempo real (Yahoo Finance .BA, Google Finance :BCBA y "
        "DolarApi). Endpoint público y de solo lectura: el Mark-To-Market "
        "de las tenencias lo persiste exclusivamente la sincronización de fondo del backend con "
        "el último precio real descargado. refresh=true solo aplica a usuarios autenticados; "
        "para llamadas anónimas se ignora. Con un token vencido o inválido responde 401 y con "
        "una cuenta inactiva, 403."
    ),
    responses={401: {"model": APIErrorResponse}, 403: {"model": APIErrorResponse}},
)
async def get_live_market_quotes(
    category: str | None = Query(
        default=None, description="Filtro opcional: ALL | STOCK | CEDEAR | BOND"
    ),
    refresh: bool = Query(
        default=False,
        description="Forzar actualización en vivo sin usar la caché TTL (requiere autenticación)",
    ),
    token: str | None = Depends(optional_oauth2_scheme),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """
    Endpoint de solo lectura para cotizaciones de mercado en tiempo real multi-fuente.
    """
    # Without a token refresh is ignored rather than rejected: the public market view sends
    # it on manual refresh. A bad token gets 401 so the client refreshes it.
    force_refresh = refresh and token is not None
    if force_refresh:
        await resolve_active_user(token, db)
    batch = await PublicMarket10YProvider.fetch_live_quotes_batch(
        force_refresh=force_refresh,
        on_connector_attempt=default_metrics.record_connector_call,
    )
    quotes_list: list[dict[str, Any]] = batch.get("quotes", [])

    # Filtrar por categoría si se especifica
    filtered_quotes = quotes_list
    if category and category.strip().upper() not in ("ALL", ""):
        cat_upper = category.strip().upper()
        if cat_upper in ("STOCK", "ACCIONES"):
            filtered_quotes = [q for q in quotes_list if q.get("asset_type") == "STOCK"]
        elif cat_upper == "CEDEAR":
            filtered_quotes = [q for q in quotes_list if q.get("asset_type") == "CEDEAR"]
        elif cat_upper in ("BOND", "BONOS"):
            filtered_quotes = [q for q in quotes_list if q.get("asset_type") == "BOND"]

    response_data = {
        "quotes": filtered_quotes,
        "ccl_rate": batch.get("ccl_rate", 1668.0),
        "mep_rate": batch.get("mep_rate", 1581.0),
        "data_source": PublicMarket10YProvider.resolve_batch_data_source(filtered_quotes),
        "updated_at": batch.get("updated_at"),
        "is_market_open": batch.get("is_market_open", False),
        "market_open_time": batch.get("market_open_time", "10:30"),
        "market_close_time": batch.get("market_close_time", "18:00"),
        "sessions": batch.get("sessions") or PublicMarket10YProvider.sessions_payload(),
        # Frescura del último precio real (L-03): STALE si los precios retenidos superan el TTL
        **PublicMarket10YProvider.freshness_payload(),
    }
    return APIResponse[dict[str, Any]](data=response_data, meta=_build_meta())


@router.get(
    "/cedear-gaps",
    response_model=APIResponse[CedearGapsResponseDTO],
    status_code=status.HTTP_200_OK,
    summary="Brechas proyectadas informativas de CEDEARs fuera de rueda BYMA (solo lectura)",
    description=(
        "Calcula la paridad teórica en ARS y la brecha porcentual respecto al último cierre "
        "BYMA usando el precio en EE.UU. y el CCL de DolarApi en memoria. Endpoint público, "
        "100% informativo y de solo lectura: nunca dispara descargas HTTP salientes."
    ),
)
async def get_cedear_overnight_gaps() -> APIResponse[CedearGapsResponseDTO]:
    await PublicMarket10YProvider.sync_shared_state_if_stale()
    now_utc = PublicMarket10YProvider._CLOCK().astimezone(UTC)
    raw_gaps = PublicMarket10YProvider.compute_cedear_gaps_payload(now=now_utc)
    raw_sessions = PublicMarket10YProvider.sessions_payload(now=now_utc)
    dto = CedearGapsResponseDTO(
        gaps={ticker: CedearOvernightGapDTO(**payload) for ticker, payload in raw_gaps.items()},
        sessions={cal: MarketSessionSummaryDTO(**summary) for cal, summary in raw_sessions.items()},
        as_of=now_utc,
        informational_only=True,
    )
    return APIResponse[CedearGapsResponseDTO](data=dto, meta=_build_meta())


@router.get(
    "/freshness",
    response_model=APIResponse[MarketDataFreshnessDTO],
    status_code=status.HTTP_200_OK,
    summary="Frescura de los precios reales en memoria (solo lectura)",
    description=(
        "Clasifica el último precio real descargado como LIVE, DELAYED o STALE según el TTL "
        "configurado (MARKET_DATA_STALE_AFTER_SECONDS). Público y sin llamadas a proveedores: "
        "lee el estado en memoria del Live State Ratchet."
    ),
)
async def get_market_data_freshness() -> APIResponse[MarketDataFreshnessDTO]:
    status_payload = PublicMarket10YProvider.freshness_payload()
    return APIResponse[MarketDataFreshnessDTO](
        data=MarketDataFreshnessDTO(**status_payload), meta=_build_meta()
    )


@router.get(
    "/quote/{ticker}",
    response_model=APIResponse[MarketQuoteDTO],
    status_code=status.HTTP_200_OK,
    summary="Obtener cotización en tiempo real",
    description="Recupera la cotización atómica en vivo para el ticker especificado, utilizando caché en memoria.",
    dependencies=[Depends(get_current_active_user)],
    responses={
        401: {"model": APIErrorResponse},
        403: {"model": APIErrorResponse},
        404: {"model": APIErrorResponse},
        422: {"model": APIErrorResponse},
        429: {"model": APIErrorResponse},
    },
)
async def get_market_quote(
    ticker: str,
    market_service: MarketHistoryService = Depends(get_market_service),
):
    """
    Endpoint de cotización instantánea en vivo con validación estricta de ticker.
    """
    if not TICKER_REGEX.match(ticker):
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="INVALID_TICKER_FORMAT",
            message="Formato de ticker inválido. Solo se admiten caracteres alfanuméricos en mayúsculas, puntos y guiones.",
            details=[
                SubErrorDetail(
                    field="ticker",
                    issue=f"El valor '{ticker}' no cumple con el patrón ^[A-Z0-9.-]+$",
                )
            ],
        )

    try:
        quote = await market_service.get_quote_with_cache(ticker)
        return APIResponse[MarketQuoteDTO](data=quote, meta=_build_meta())
    except TickerNotFoundError:
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="TICKER_NOT_FOUND",
            message=f"El ticker '{ticker}' no fue encontrado en el proveedor de mercado.",
        )
    except RateLimitExceededError:
        return _error_response(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMIT_EXCEEDED",
            message="Se ha superado el límite de tasa de solicitudes con el proveedor de mercado.",
        )
    except SecuritySSRFViolationError as exc:
        return _error_response(
            status_code=status.HTTP_403_FORBIDDEN,
            code="SECURITY_SSRF_VIOLATION",
            message=f"Acceso bloqueado por controles de seguridad anti-SSRF: {exc}",
        )


@router.get(
    "/history/{ticker}",
    response_model=APIResponse[list[Any]],
    status_code=status.HTTP_200_OK,
    summary="Consultar serie temporal histórica OHLCV",
    description=(
        "Retorna barras históricas con persistencia relacional o descarga en vivo "
        "multi-timeframe de Yahoo Finance v8. El modo en vivo es público solo para el universo "
        "BYMA curado. Los demás tickers requieren autenticación. El modo por rango de fechas "
        "persiste barras y requiere rol TRADER o ADMIN."
    ),
    responses={
        401: {"model": APIErrorResponse},
        403: {"model": APIErrorResponse},
        404: {"model": APIErrorResponse},
        422: {"model": APIErrorResponse},
        429: {"model": APIErrorResponse},
    },
)
async def get_market_history(
    ticker: str,
    timeframe: str = Query(
        default="1M",
        description=(
            "Granularidad temporal. Modo en vivo: 1D | 1W | 1M | 1Y (otro valor responde 422). "
            "Modo por rango de fechas: un valor de Timeframe (p. ej. 1d)"
        ),
    ),
    start_date: date | None = Query(
        default=None, description="Fecha inicial inclusiva opcional (YYYY-MM-DD)"
    ),
    end_date: date | None = Query(
        default=None, description="Fecha final inclusiva opcional (YYYY-MM-DD)"
    ),
    current_user: UserModel | None = Depends(get_optional_active_user),
    market_service: MarketHistoryService = Depends(get_market_service),
):
    """
    Endpoint para consulta e ingesta incremental de series temporales OHLCV.
    """
    if not TICKER_REGEX.match(ticker):
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="INVALID_TICKER_FORMAT",
            message="Formato de ticker inválido. Solo se admiten caracteres alfanuméricos en mayúsculas, puntos y guiones.",
            details=[
                SubErrorDetail(
                    field="ticker",
                    issue=f"El valor '{ticker}' no cumple con el patrón ^[A-Z0-9.-]+$",
                )
            ],
        )

    persists_bars = start_date is not None and end_date is not None
    if current_user is None and (persists_bars or ticker not in BYMA_CURATED_UNIVERSE_MAP):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # R1-001: self-registered VIEWER accounts must not trigger fetches that persist bars
    if persists_bars:
        await require_trader_or_admin(current_user)

    if start_date is not None and end_date is not None:
        if start_date > end_date:
            return _error_response(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="INVALID_DATE_RANGE",
                message=f"La fecha de inicio ({start_date}) debe ser anterior o igual a la fecha de fin ({end_date}).",
                details=[
                    SubErrorDetail(
                        field="start_date",
                        issue=f"start_date ({start_date}) > end_date ({end_date})",
                    )
                ],
            )

        try:
            tf_enum = (
                Timeframe(timeframe) if timeframe in [t.value for t in Timeframe] else Timeframe.D1
            )
            bars = await market_service.get_or_fetch_bars(
                ticker=ticker,
                start_date=start_date,
                end_date=end_date,
                timeframe=tf_enum,
            )
            return APIResponse[list[Any]](data=bars, meta=_build_meta())
        except TickerNotFoundError:
            return _error_response(
                status_code=status.HTTP_404_NOT_FOUND,
                code="TICKER_NOT_FOUND",
                message=f"El ticker '{ticker}' no fue encontrado en el proveedor de mercado.",
            )
        except RateLimitExceededError:
            return _error_response(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                code="RATE_LIMIT_EXCEEDED",
                message="Se ha superado el límite de tasa de solicitudes con el proveedor de mercado.",
            )
        except SecuritySSRFViolationError as exc:
            return _error_response(
                status_code=status.HTTP_403_FORBIDDEN,
                code="SECURITY_SSRF_VIOLATION",
                message=f"Acceso bloqueado por controles de seguridad anti-SSRF: {exc}",
            )
    else:
        # Modo multi-timeframe en tiempo real para gráficos interactivos (1D, 1W, 1M, 1Y)
        tf_str = timeframe.upper()
        # An arbitrary value would mint a new cache key and force an outbound fetch
        if tf_str not in _LIVE_TIMEFRAMES:
            return _error_response(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="INVALID_TIMEFRAME",
                message="Granularidad inválida para el modo en vivo. Valores admitidos: "
                + ", ".join(sorted(_LIVE_TIMEFRAMES))
                + ".",
                details=[
                    SubErrorDetail(
                        field="timeframe",
                        issue=f"El valor '{timeframe}' no es 1D, 1W, 1M ni 1Y",
                    )
                ],
            )
        bars_raw = await PublicMarket10YProvider.fetch_live_historical_bars(
            ticker,
            timeframe=tf_str,
            on_connector_attempt=default_metrics.record_connector_call,
        )
        return APIResponse[list[Any]](data=bars_raw, meta=_build_meta())


@router.get(
    "/fx/mep",
    response_model=APIResponse[FXRateDTO],
    status_code=status.HTTP_200_OK,
    summary="Calcular tipo de cambio implícito Dólar MEP",
    description="Determina el tipo de cambio financiero MEP en tiempo real a partir de cotizaciones en ARS y USD.",
    dependencies=[Depends(get_current_active_user)],
    responses={
        401: {"model": APIErrorResponse},
        403: {"model": APIErrorResponse},
        404: {"model": APIErrorResponse},
        422: {"model": APIErrorResponse},
    },
)
async def get_fx_mep(
    local_ticker: str = Query(
        default="AL30", description="Ticker del activo en moneda local (ARS)"
    ),
    usd_ticker: str = Query(default="AL30D", description="Ticker del activo en dólares (USD)"),
    market_service: MarketHistoryService = Depends(get_market_service),
):
    """
    Endpoint para cotización y cálculo analítico de tipo de cambio MEP implícito.
    """
    for field_name, t in [("local_ticker", local_ticker), ("usd_ticker", usd_ticker)]:
        if not TICKER_REGEX.match(t):
            return _error_response(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="INVALID_TICKER_FORMAT",
                message=f"Formato de ticker inválido en '{field_name}'. Solo se admiten caracteres alfanuméricos en mayúsculas, puntos y guiones.",
                details=[
                    SubErrorDetail(
                        field=field_name,
                        issue=f"El valor '{t}' no cumple con el patrón ^[A-Z0-9.-]+$",
                    )
                ],
            )

    try:
        local_quote = await market_service.get_quote_with_cache(local_ticker)
    except TickerNotFoundError:
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="TICKER_NOT_FOUND",
            message=f"El ticker local '{local_ticker}' no fue encontrado en el proveedor de mercado.",
        )

    try:
        usd_quote = await market_service.get_quote_with_cache(usd_ticker)
    except TickerNotFoundError:
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="TICKER_NOT_FOUND",
            message=f"El ticker en USD '{usd_ticker}' no fue encontrado en el proveedor de mercado.",
        )

    try:
        fx_dto = calculate_mep_rate(local_quote=local_quote, usd_quote=usd_quote)
        return APIResponse[FXRateDTO](data=fx_dto, meta=_build_meta())
    except FXCalculatorError as exc:
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="FX_CALCULATION_ERROR",
            message=f"Error en el cómputo del tipo de cambio MEP: {exc}",
        )


@router.get(
    "/fx/ccl",
    response_model=APIResponse[FXRateDTO],
    status_code=status.HTTP_200_OK,
    summary="Calcular tipo de cambio implícito Dólar CCL",
    description="Determina el tipo de cambio financiero Contado con Liquidación en tiempo real a partir de activo local y ADR.",
    dependencies=[Depends(get_current_active_user)],
    responses={
        401: {"model": APIErrorResponse},
        403: {"model": APIErrorResponse},
        404: {"model": APIErrorResponse},
        422: {"model": APIErrorResponse},
    },
)
async def get_fx_ccl(
    local_ticker: str = Query(default="GGAL", description="Ticker del activo local (ej. GGAL)"),
    adr_ticker: str = Query(
        default="GGAL", description="Ticker del ADR de referencia exterior (ej. GGAL)"
    ),
    conversion_ratio: Decimal = Query(
        default=Decimal("10"), description="Ratio de conversión ADR (estrictamente > 0)"
    ),
    market_service: MarketHistoryService = Depends(get_market_service),
):
    """
    Endpoint para cotización y cálculo analítico de tipo de cambio CCL implícito.
    """
    for field_name, t in [("local_ticker", local_ticker), ("adr_ticker", adr_ticker)]:
        if not TICKER_REGEX.match(t):
            return _error_response(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                code="INVALID_TICKER_FORMAT",
                message=f"Formato de ticker inválido en '{field_name}'. Solo se admiten caracteres alfanuméricos en mayúsculas, puntos y guiones.",
                details=[
                    SubErrorDetail(
                        field=field_name,
                        issue=f"El valor '{t}' no cumple con el patrón ^[A-Z0-9.-]+$",
                    )
                ],
            )

    if conversion_ratio <= Decimal("0"):
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="INVALID_CONVERSION_RATIO",
            message="El ratio de conversión debe ser estrictamente positivo (> 0).",
            details=[
                SubErrorDetail(field="conversion_ratio", issue="conversion_ratio must be > 0")
            ],
        )

    try:
        local_quote = await market_service.get_quote_with_cache(local_ticker)
    except TickerNotFoundError:
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="TICKER_NOT_FOUND",
            message=f"El ticker local '{local_ticker}' no fue encontrado en el proveedor de mercado.",
        )

    try:
        adr_quote = await market_service.get_quote_with_cache(adr_ticker)
    except TickerNotFoundError:
        return _error_response(
            status_code=status.HTTP_404_NOT_FOUND,
            code="TICKER_NOT_FOUND",
            message=f"El ticker del ADR '{adr_ticker}' no fue encontrado en el proveedor de mercado.",
        )

    try:
        fx_dto = calculate_ccl_rate(
            local_quote=local_quote,
            adr_quote=adr_quote,
            conversion_ratio=conversion_ratio,
        )
        return APIResponse[FXRateDTO](data=fx_dto, meta=_build_meta())
    except FXCalculatorError as exc:
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="FX_CALCULATION_ERROR",
            message=f"Error en el cómputo del tipo de cambio CCL: {exc}",
        )


async def _upsert_asset_metrics_in_db(
    db: AsyncSession,
    meta: dict,
) -> AssetModel:
    """Persiste o actualiza un AssetModel con sus métricas cuantitativas de 10 años y fundamentales."""
    ticker = meta["ticker"]
    result = await db.execute(select(AssetModel).where(AssetModel.ticker == ticker))
    asset = result.scalar_one_or_none()
    now_utc = datetime.now(UTC)

    if asset is None:
        classified = classify_byma_instrument(ticker, declared_type=meta.get("asset_type"))
        raw_ratio = meta.get("cedear_ratio")
        cedear_ratio_dec: Decimal | None = None
        if raw_ratio is not None and classified.asset_type.value == "CEDEAR":
            try:
                parsed_ratio = coerce_finite_decimal(raw_ratio, "cedear_ratio").quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                )
                if abs(parsed_ratio) < Decimal("1000000000000"):
                    cedear_ratio_dec = parsed_ratio
            except ValueError:
                cedear_ratio_dec = None

        norm_sector = normalize_sector(meta.get("sector"))
        resolved_calendar = (
            MultiCalendarSessionManager()
            .resolve_calendar(
                ticker=ticker,
                asset_type=classified.asset_type.value,
                market="BYMA",
                yahoo_symbol=meta.get("yahoo_symbol"),
            )
            .calendar.value
        )
        asset = AssetModel(
            ticker=ticker,
            name=meta.get("name", ticker),
            asset_type=classified.asset_type.value,
            currency=meta.get("currency", "ARS"),
            sector=norm_sector.value,
            market="BYMA",
            market_calendar=resolved_calendar,
            price_unit=classified.price_unit,
            cedear_ratio=cedear_ratio_dec,
            underlying_ticker=meta.get("underlying_ticker"),
        )
        db.add(asset)

    asset.history_start_date = meta.get("history_start_date", "2016-11-01")
    asset.history_years_available = float(meta.get("history_years_available", 10.0))
    asset.data_points_count = int(meta.get("data_points_count", 2520))
    asset.cagr_annualized = float(meta.get("cagr_annualized", 0.12))
    asset.volatility_annualized = float(meta.get("volatility_annualized", 0.25))
    asset.sharpe_ratio = float(meta.get("sharpe_ratio", 0.48))
    asset.sortino_ratio = float(meta.get("sortino_ratio", 0.68))
    asset.max_drawdown = float(meta.get("max_drawdown", 0.28))
    asset.beta_market = float(meta.get("beta_market", 1.0))
    asset.var_95_daily = float(meta.get("var_95_daily", 0.026))
    asset.pe_ratio = meta.get("pe_ratio")
    asset.pb_ratio = meta.get("pb_ratio")
    asset.roe_pct = meta.get("roe_pct")
    asset.debt_to_equity = meta.get("debt_to_equity")
    asset.dividend_yield_pct = meta.get("dividend_yield_pct")
    asset.market_cap_usd = meta.get("market_cap_usd")
    asset.ytm_tir_pct = meta.get("ytm_tir_pct")
    asset.modified_duration = meta.get("modified_duration")
    asset.parity_pct = meta.get("parity_pct")
    asset.metrics_payload = meta
    asset.metrics_updated_at = now_utc
    asset.price_observed_at = None
    return asset


@router.get(
    "/metrics/{ticker}",
    response_model=APIResponse[AssetFundamentalQuantMetricsDTO],
    status_code=status.HTTP_200_OK,
    summary="Obtener métricas cuantitativas de 10 años y fundamentales de un activo",
    description=(
        "Retorna las métricas históricas de hasta 10 años (o máxima antigüedad "
        "desde su emisión) e indicadores fundamentales / renta fija. Solo lectura: devuelve "
        "lo persistido sobre la base calibrada. live=true requiere rol ADMIN y no persiste."
    ),
    responses={
        401: {"model": APIErrorResponse},
        403: {"model": APIErrorResponse},
        422: {"model": APIErrorResponse},
    },
)
async def get_asset_10y_metrics(
    ticker: str,
    live: bool = Query(
        default=False,
        description="Enriquecer desde Yahoo Finance v8 en vivo sin persistir (solo ADMIN)",
    ),
    current_user: UserModel = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    # T-1.0.1: el acceso a proveedores externos disparado por el cliente queda reservado a ADMIN
    if live:
        await require_admin(current_user)

    normalized = ticker.strip().upper()
    if not TICKER_REGEX.match(normalized):
        return _error_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="INVALID_TICKER_FORMAT",
            message="Formato de ticker inválido.",
            details=[SubErrorDetail(field="ticker", issue=f"Valor inválido: '{ticker}'")],
        )

    meta = await PublicMarket10YProvider.fetch_live_or_calibrated_metrics(
        normalized,
        attempt_network=live,
        on_connector_attempt=default_metrics.record_connector_call,
    )
    if live:
        dto = AssetFundamentalQuantMetricsDTO(**meta)
    else:
        # Lectura pura: lo persistido pisa la base calibrada (un payload puede ser parcial)
        stored = await db.scalar(
            select(AssetModel.metrics_payload).where(AssetModel.ticker == meta["ticker"])
        )
        dto = _overlay_stored_metrics(meta, stored)
    return APIResponse[AssetFundamentalQuantMetricsDTO](data=dto, meta=_build_meta())


def _overlay_stored_metrics(
    base: dict[str, Any], stored: dict[str, Any] | None
) -> AssetFundamentalQuantMetricsDTO:
    """
    Overlays a stored metrics payload onto the calibrated base. Values that fail the DTO
    contract are dropped and fall back to the base. Provenance fields only come from a stored
    payload that holds the whole metric set: a price-only payload must not relabel it.
    """
    overlay = {k: v for k, v in (stored or {}).items() if k in _OVERLAY_FIELDS and v is not None}
    try:
        return AssetFundamentalQuantMetricsDTO(**{**base, **_without_partial_provenance(overlay)})
    except ValidationError as exc:
        invalid = {err["loc"][0] for err in exc.errors() if err["loc"]}
        logger.warning(
            "stored_metrics_dropped ticker=%s fields=%s", base.get("ticker"), sorted(invalid)
        )
        valid = {k: v for k, v in overlay.items() if k not in invalid}
    try:
        return AssetFundamentalQuantMetricsDTO(**{**base, **_without_partial_provenance(valid)})
    except ValidationError:
        # A model-level rule blames no single field: serve the calibrated base unchanged
        logger.warning("stored_metrics_ignored ticker=%s", base.get("ticker"))
        return AssetFundamentalQuantMetricsDTO(**base)


def _without_partial_provenance(overlay: dict[str, Any]) -> dict[str, Any]:
    if _REQUIRED_METRIC_FIELDS <= overlay.keys():
        return overlay
    return {k: v for k, v in overlay.items() if k not in _PROVENANCE_FIELDS}


@router.post(
    "/sync-metrics",
    response_model=APIResponse[MarketSyncMetricsResponseDTO],
    status_code=status.HTTP_200_OK,
    summary="Sincronizar y persistir métricas cuantitativas 10Y y fundamentales en la Base de Datos",
    description="Actualiza todos los activos del catálogo institucional BYMA y la tabla assets con métricas de 10 años.",
    dependencies=[Depends(require_admin)],
    responses={401: {"model": APIErrorResponse}, 403: {"model": APIErrorResponse}},
)
async def sync_all_market_metrics(
    live: bool = Query(default=False, description="Intentar conexión a Yahoo Finance v8 en vivo"),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    res = await db.execute(select(AssetModel.ticker))
    existing_tickers = {row[0] for row in res.all() if row[0]}
    all_tickers = sorted(existing_tickers.union(set(CALIBRATED_10Y_METRICS_CATALOG.keys())))

    dtos: list[AssetFundamentalQuantMetricsDTO] = []
    for t in all_tickers:
        meta = await PublicMarket10YProvider.fetch_live_or_calibrated_metrics(
            t,
            attempt_network=live,
            on_connector_attempt=default_metrics.record_connector_call,
        )
        await _upsert_asset_metrics_in_db(db, meta)
        dtos.append(AssetFundamentalQuantMetricsDTO(**meta))

    await db.commit()
    response_dto = MarketSyncMetricsResponseDTO(
        synced_count=len(dtos),
        tickers=all_tickers,
        metrics=dtos,
    )
    return APIResponse[MarketSyncMetricsResponseDTO](data=response_dto, meta=_build_meta())
