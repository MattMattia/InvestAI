from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.models.fx import Currency
from app.domain.services.cash_movement import CashDirection
from app.schemas.decimal_types import (
    NonNegativeMoney,
    PositiveMoney,
    PositiveQuantity,
)


class AssetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ticker: str
    name: str
    asset_type: str
    currency: str
    sector: str
    market: str
    price_unit: int = 1
    cedear_ratio: Decimal | None = None
    underlying_ticker: str | None = None


class HoldingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ticker: str = Field(..., description="Ticker o código de especie")
    quantity: PositiveQuantity = Field(..., description="Cantidad nominal de títulos")
    average_buy_price: NonNegativeMoney = Field(
        default=Decimal("0"), description="Precio de compra promedio"
    )
    current_price: NonNegativeMoney = Field(
        default=Decimal("0"), description="Cotización actual de mercado"
    )
    currency: str = Field(default="ARS", description="Moneda (ARS o USD)")
    market: str | None = Field(default="BYMA", description="Plaza bursátil")
    asset_type: str | None = Field(default=None, description="Tipo de activo")
    sector: str | None = Field(default="OTHER", description="Sector económico")

    @field_validator("ticker")
    @classmethod
    def validate_ticker(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("El ticker no puede estar vacío.")
        return v.strip().upper()


class HoldingUpsert(HoldingCreate):
    """Input schema for POST /portfolios/{id}/holdings with optimistic locking (L-08c, OBS-G1-08a)."""

    expected_version: int | None = Field(
        default=None,
        ge=1,
        description="Versión esperada de la posición al actualizar una tenencia existente.",
    )


class HoldingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    portfolio_id: str
    asset_ticker: str
    version: int
    quantity: Decimal
    average_buy_price: Decimal
    current_price: Decimal
    price_unit: int = 1
    price_freshness: Literal["LIVE", "DELAYED", "STALE"] = "STALE"
    price_is_real: bool = False
    market_value_native: Decimal = Decimal("0.00")
    total_cost_native: Decimal = Decimal("0.00")
    unrealized_pnl_native: Decimal = Decimal("0.00")
    total_cost: Decimal | None = Decimal("0.00")
    market_value: Decimal | None = Decimal("0.00")
    unrealized_pnl: Decimal | None = Decimal("0.00")
    unrealized_pnl_pct: Decimal = Decimal("0.00")
    market_value_usd: Decimal | None = None
    weight_pct: Decimal | None = None
    scale_warning: str | None = None
    asset: AssetResponse | None = None


class PortfolioCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(default="Mi Cartera Principal", min_length=1, max_length=255)
    investor_profile: str = Field(
        default="MODERATE", description="Perfil del inversor: CONSERVATIVE, MODERATE, AGGRESSIVE"
    )
    cash_balance_ars: NonNegativeMoney = Field(default=Decimal("0"))
    cash_balance_usd: NonNegativeMoney = Field(default=Decimal("0"))
    holdings: list[HoldingCreate] | None = None

    @field_validator("investor_profile")
    @classmethod
    def validate_investor_profile(cls, v: str) -> str:
        v_upper = v.strip().upper()
        if v_upper not in {"CONSERVATIVE", "MODERATE", "AGGRESSIVE"}:
            raise ValueError("El perfil del inversor debe ser CONSERVATIVE, MODERATE o AGGRESSIVE.")
        return v_upper


class PortfolioUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=255)
    investor_profile: str | None = Field(
        default=None, description="Perfil del inversor: CONSERVATIVE, MODERATE, AGGRESSIVE"
    )

    @field_validator("investor_profile")
    @classmethod
    def validate_investor_profile(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v_upper = v.strip().upper()
        if v_upper not in {"CONSERVATIVE", "MODERATE", "AGGRESSIVE"}:
            raise ValueError("El perfil del inversor debe ser CONSERVATIVE, MODERATE o AGGRESSIVE.")
        return v_upper


class CashMovementCreate(BaseModel):
    """Deposit or withdrawal applied to the current balance of one currency."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    currency: Literal[Currency.ARS, Currency.USD] = Field(..., description="Moneda de la caja")
    direction: CashDirection = Field(..., description="DEPOSIT o WITHDRAW")
    amount: PositiveMoney = Field(..., description="Monto del movimiento (> 0)")


class PortfolioListItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    name: str
    investor_profile: str = "MODERATE"
    cash_balance_ars: Decimal
    cash_balance_usd: Decimal
    total_market_value_ars: Decimal | None = None
    total_market_value_usd: Decimal | None = None
    total_cost_ars: Decimal | None = None
    unrealized_pnl_ars: Decimal | None = None
    unrealized_pnl_pct: Decimal | None = None
    subtotal_ars: Decimal = Decimal("0.00")
    subtotal_usd: Decimal = Decimal("0.00")
    fx_ccl_used: Decimal | None = None
    fx_data_freshness: str = "STALE"
    stale_tickers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    valuation_status: Literal["OK", "PARTIAL_STALE", "FX_UNAVAILABLE"] = "OK"
    holdings_count: int
    version: int
    updated_at: datetime


class PortfolioResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    name: str
    investor_profile: str = "MODERATE"
    cash_balance_ars: Decimal
    cash_balance_usd: Decimal
    total_market_value_ars: Decimal | None = None
    total_market_value_usd: Decimal | None = None
    total_cost_ars: Decimal | None = None
    unrealized_pnl_ars: Decimal | None = None
    unrealized_pnl_pct: Decimal | None = None
    subtotal_ars: Decimal = Decimal("0.00")
    subtotal_usd: Decimal = Decimal("0.00")
    fx_ccl_used: Decimal | None = None
    fx_data_freshness: str = "STALE"
    stale_tickers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    valuation_status: Literal["OK", "PARTIAL_STALE", "FX_UNAVAILABLE"] = "OK"
    holdings_count: int
    holdings: list[HoldingResponse]
    version: int
    updated_at: datetime
