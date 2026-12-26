from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db_session, require_trader_or_admin
from app.domain.models.asset import rescale_quote_price
from app.domain.models.portfolio import Holding
from app.domain.services.ingestion.base_parser import MAX_REPORT_SIZE_BYTES
from app.domain.services.order_settlement import resolve_settlement_currency
from app.domain.services.portfolio_valuation import normalize_imported_bond_prices
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.user import UserModel
from app.schemas.ingestion import IngestionUploadResponse
from app.services.parsers.universal_parser import IngestionReport, UniversalHoldingParser
from app.services.portfolio_service import (
    ensure_asset,
    get_user_portfolio_or_404,
    tickers_held_elsewhere,
)

router = APIRouter()

_ZERO = Decimal("0")


def _prices_in_stored_unit(
    row: Holding, asset: AssetModel, report: IngestionReport
) -> tuple[Decimal, Decimal, bool]:
    """Return (purchase price, current price, scale verified) in the quote unit of the asset."""
    ticker = asset.ticker
    file_unit = row.asset.price_unit
    verified = report.scale_verified_by_ticker.get(ticker, False)
    if file_unit == asset.price_unit or asset.price_unit == 1:
        return (
            rescale_quote_price(row.average_buy_price, file_unit, asset.price_unit),
            rescale_quote_price(row.current_price, file_unit, asset.price_unit),
            verified,
        )

    # The file does not identify the stored bond, so its scale is checked against the totals
    evidence = report.scale_evidence_by_ticker[ticker]
    checked = normalize_imported_bond_prices(
        ticker=ticker,
        price_unit=asset.price_unit,
        quantity=row.quantity,
        purchase_price=evidence.purchase_price,
        current_price=evidence.current_price,
        current_total=evidence.current_total,
        initial_total=evidence.initial_total,
    )
    if checked.warning is not None:
        report.warnings.append(checked.warning)
    buy_price = checked.purchase_price if checked.purchase_price is not None else _ZERO
    market_price = checked.current_price if checked.current_price is not None else buy_price
    return buy_price, market_price, checked.scale_verified


@router.post("/{id}/upload", response_model=IngestionUploadResponse, status_code=status.HTTP_200_OK)
async def upload_portfolio_file(
    id: str,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    file: UploadFile = File(...),
    expected_version: Annotated[
        int | None,
        Query(
            ge=1,
            description="Versión esperada de la cartera para control optimista (L-08c, OBS-G1-08a).",
        ),
    ] = None,
) -> IngestionUploadResponse:
    """
    Broker-agnostic universal file ingestion endpoint.
    Parses CSV or Excel reports (including Balanz exports), sanitizes tabular data,
    persists valid holdings into the portfolio, and returns an execution report.
    Enforces RBAC (TRADER or ADMIN) and anti-IDOR/BOLA tenant isolation.
    """
    try:
        await get_user_portfolio_or_404(id, current_user, db)

        filename = file.filename or "holdings.csv"
        ext = filename.split(".")[-1].lower() if "." in filename else "csv"
        file_format = "xlsx" if ext in ("xlsx", "xls") else "csv"

        content = await file.read(MAX_REPORT_SIZE_BYTES + 1)
    finally:
        await file.close()

    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo subido está vacío.",
        )

    if len(content) > MAX_REPORT_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="El archivo subido excede el límite máximo de 10 MB.",
        )

    parser = UniversalHoldingParser()
    report = parser.parse(content=content, file_format=file_format)

    # Persist successfully parsed positions; the lock is taken only after parsing
    portfolio = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
    if expected_version is not None and portfolio.version != expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Conflicto de versión en la cartera: esperada {expected_version}, "
                f"actual {portfolio.version}."
            ),
        )

    # Ensure all assets in alphabetical ticker order before mutating rows (L-08c §2.2)
    assets_by_ticker: dict[str, AssetModel] = {}
    first_holding_by_ticker: dict[str, Holding] = {}
    for domain_h in report.holdings:
        first_holding_by_ticker.setdefault(domain_h.asset.ticker.strip().upper(), domain_h)
    for norm_ticker in sorted(first_holding_by_ticker):
        domain_h = first_holding_by_ticker[norm_ticker]
        assets_by_ticker[norm_ticker] = await ensure_asset(
            db=db,
            ticker=domain_h.asset.ticker,
            asset_type=domain_h.asset.asset_type.value,
            currency=domain_h.currency.value,
            market="BYMA",
            sector=domain_h.asset.sector.value,
        )

    for domain_h in report.holdings:
        asset = assets_by_ticker[domain_h.asset.ticker.strip().upper()]

        try:
            buy_price, market_price, scale_verified = _prices_in_stored_unit(
                domain_h, asset, report
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc

        stmt = select(HoldingModel).where(
            HoldingModel.portfolio_id == portfolio.id,
            HoldingModel.asset_ticker == asset.ticker,
        )
        result = await db.execute(stmt)
        existing_holding = result.scalar_one_or_none()

        # Never read a price in a currency other than the one the asset is stored in
        file_currency = domain_h.currency.value
        asset_currency = resolve_settlement_currency(asset.ticker, asset.currency)
        price_usable = True
        currency_changed = False
        if file_currency != asset_currency and asset.ticker not in report.tickers_without_currency:
            if await tickers_held_elsewhere(db, {asset.ticker}, portfolio.id):
                price_usable = False
                report.warnings.append(
                    f"{asset.ticker}: el archivo informa el precio en {file_currency} y el activo "
                    f"está registrado en {asset_currency}; se importó la cantidad y se descartó "
                    "el precio."
                )
            elif existing_holding is not None and not (buy_price > _ZERO and market_price > _ZERO):
                # Stored values cannot be relabelled into another currency
                price_usable = False
                report.warnings.append(
                    f"{asset.ticker}: el archivo cambia la moneda de {asset_currency} a "
                    f"{file_currency} sin informar el precio de compra; se importó la cantidad y "
                    "se conservaron la moneda y los precios registrados."
                )
            else:
                asset.currency = file_currency
                asset.price_observed_at = None
                currency_changed = True

        # The parser reports a missing price as zero: never overwrite a stored value with it
        has_buy_price = price_usable and buy_price > _ZERO
        has_market_price = price_usable and market_price > _ZERO
        # Without a market price the parser repeats the purchase price: use it only as a fallback
        evidence = report.scale_evidence_by_ticker.get(asset.ticker)
        file_reports_market_price = evidence is not None and evidence.current_price is not None

        if existing_holding:
            existing_holding.quantity = domain_h.quantity
            existing_holding.version += 1
            stored_price_usable = (
                existing_holding.current_price > _ZERO
                and not currency_changed
                and not (existing_holding.price_scale_unverified and scale_verified)
            )
            replaces_market_price = has_market_price and (
                file_reports_market_price or not stored_price_usable
            )
            if has_buy_price:
                existing_holding.average_buy_price = buy_price
                if scale_verified:
                    existing_holding.price_scale_unverified = False
            if replaces_market_price:
                existing_holding.current_price = market_price
                existing_holding.price_observed_at = None
        else:
            new_holding = HoldingModel(
                portfolio_id=portfolio.id,
                asset_ticker=asset.ticker,
                quantity=domain_h.quantity,
                average_buy_price=buy_price if price_usable else _ZERO,
                current_price=market_price if price_usable else _ZERO,
                price_scale_unverified=False,
                price_observed_at=None,
                version=1,
            )
            db.add(new_holding)

    if report.holdings:
        portfolio.version += 1
    await db.flush()

    return IngestionUploadResponse(
        portfolio_id=portfolio.id,
        total_rows=report.total_rows,
        valid_records_count=report.valid_records_count,
        discarded_records_count=report.discarded_records_count,
        is_successful=report.is_successful,
        has_partial_errors=report.has_partial_errors,
        errors=report.errors,
        warnings=report.warnings,
    )
