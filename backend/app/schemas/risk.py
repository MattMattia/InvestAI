from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.decimal_types import (
    OptionalNonNegativePercentage,
    PercentageDecimal,
    PositivePrice,
)


class RuleResultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rule_id: str
    rule_name: str
    severity: str
    passed: bool
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime


class RiskAssessmentReportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    portfolio_id: str
    portfolio_name: str
    compliance_status: str
    total_rules_evaluated: int
    passed_rules_count: int
    failed_rules_count: int
    critical_alerts_count: int
    warning_alerts_count: int
    evaluated_at: datetime
    results: list[RuleResultResponse]
    snapshot_id: str | None = None


class RiskAuditSnapshotResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    portfolio_id: str
    compliance_status: str
    total_rules_evaluated: int
    critical_alerts_count: int
    notification_status: str
    created_at: datetime
    report_payload: dict[str, Any]


class TargetAllocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ticker: str = Field(..., description="Ticker del activo")
    target_weight: PercentageDecimal = Field(..., description="Ponderación objetivo % (0-100)")
    tolerance_band: OptionalNonNegativePercentage = Field(
        default=None,
        description="Banda de tolerancia % (+/-). Si se omite, se infiere del perfil del inversor.",
    )

    @field_validator("ticker")
    @classmethod
    def validate_ticker(cls, v: str) -> str:
        return v.strip().upper()


class RebalanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    targets: list[TargetAllocationInput] | None = Field(
        default=None,
        description="Lista de asignaciones objetivo manuales. Si se omite o se indica strategy cuantitativa, el motor 10Y calcula los pesos óptimos.",
    )
    strategy: str | None = Field(
        default=None,
        description="Modelo cuantitativo 10Y: AUTO, CONSERVATIVE, MODERATE, AGGRESSIVE, EQUAL_WEIGHT, MIN_VARIANCE, RISK_PARITY, MAX_SHARPE",
    )
    tolerance_band: OptionalNonNegativePercentage = Field(
        default=None,
        description="Banda de tolerancia global % (+/-) aplicada cuando los pesos objetivo son generados por el motor 10Y",
    )
    custom_prices: dict[str, PositivePrice] | None = Field(
        default=None, description="Precios de mercado opcionales"
    )
    fx_ccl: PositivePrice | None = Field(
        default=None, description="Override diagnóstico opcional de dólar CCL"
    )
    include_hold: bool = Field(default=False, description="Incluir órdenes de tipo HOLD")


class RebalanceOrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ticker: str
    side: str
    currency: str = "ARS"
    price_unit: int = 1
    is_executable: bool = True
    price_freshness: str = "STALE"
    current_weight: Decimal
    target_weight: Decimal
    delta_weight: Decimal
    delta_amount: Decimal
    estimated_shares: int
    price_used: Decimal
    justification: str


REBALANCE_SIMULATION_NOTICE = (
    "Los pesos objetivo se calcularon con retornos simulados "
    "(modelo factorial calibrado), no con historia real de mercado."
)


class RebalancePlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    portfolio_id: str
    strategy_used: str = "CUSTOM_TARGETS"
    asset_metrics: list[dict[str, Any]] = Field(default_factory=list)
    orders: list[RebalanceOrderResponse]
    total_buy_amount: Decimal
    total_sell_amount: Decimal
    net_cash_flow: Decimal
    available_cash: Decimal
    is_liquidity_sufficient: bool
    liquidity_warning: str | None = None
    returns_source: Literal[
        "SIMULATED_10Y_FACTOR_MODEL",
        "CUSTOM_TARGETS",
        "EQUAL_WEIGHT",
        "SINGLE_ASSET",
    ] = "CUSTOM_TARGETS"
    is_simulated_data: bool = False
    simulation_notice: str | None = None
