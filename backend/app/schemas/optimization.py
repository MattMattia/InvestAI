from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TAIL_RISK_SIMULATION_NOTICE = (
    "Métricas calculadas con retornos simulados (semilla fija), no con series históricas reales."
)
OPTIMIZATION_SYNTHETIC_NOTICE = (
    "Optimización y riesgo de cola calculados con retornos simulados "
    "(semilla fija), no con historia real de mercado."
)
OPTIMIZATION_PARTIAL_NOTICE = (
    "Pesos calculados con matriz de covarianza provista; "
    "riesgo de cola estimado con retornos simulados."
)


class OptimizationMethod(str, Enum):
    MINIMUM_VARIANCE = "MINIMUM_VARIANCE"
    RISK_PARITY = "RISK_PARITY"


class TailRiskMetrics(BaseModel):
    """Métricas estandarizadas de riesgo de cola y distribución de retornos."""

    model_config = ConfigDict(frozen=True)

    skewness: float = Field(description="Asimetría de la distribución de retornos (Skewness)")
    kurtosis: float = Field(description="Exceso de curtosis relativo a la distribución normal")
    var_historical: float = Field(
        description="Value at Risk empírico / histórico (magnitud de pérdida)"
    )
    var_parametric: float = Field(
        description="Value at Risk paramétrico gaussiano (magnitud de pérdida)"
    )
    cvar_historical: float = Field(
        description="Conditional VaR / Expected Shortfall (magnitud de pérdida esperada)"
    )
    confidence_level: float = Field(
        default=0.95, description="Nivel de confianza alpha utilizado (ej. 0.95)"
    )
    fx_ccl_used: Decimal | None = Field(
        default=None, description="Tipo de cambio CCL real utilizado para consolidación"
    )
    stale_tickers: list[str] = Field(
        default_factory=list,
        description="Tickers valuados sin cotización real vigente",
    )
    returns_source: Literal["USER_SUPPLIED", "SYNTHETIC_RETURNS", "NONE"] = Field(
        default="SYNTHETIC_RETURNS",
        description="Origen de los retornos utilizados para calcular riesgo de cola",
    )
    is_simulated_data: bool = Field(
        default=True,
        description="Indica si las métricas de cola fueron calculadas con retornos simulados",
    )
    simulation_notice: str | None = Field(
        default=TAIL_RISK_SIMULATION_NOTICE,
        description="Aviso explícito cuando los retornos son simulados",
    )


class OptimizationRequest(BaseModel):
    """Parámetros de configuración para la optimización cuantitativa de cartera."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    method: OptimizationMethod | None = Field(
        default=OptimizationMethod.MINIMUM_VARIANCE,
        description="Algoritmo de optimización: 'MINIMUM_VARIANCE' o 'RISK_PARITY'",
    )
    returns: list[list[float]] | None = Field(
        default=None,
        description="Matriz opcional de retornos periódicos de dimensión (T observaciones x N activos)",
    )
    covariance_matrix: list[list[float]] | None = Field(
        default=None, description="Matriz de covarianza opcional de dimensión (N x N)"
    )
    tickers: list[str] | None = Field(
        default=None,
        description="Subconjunto opcional de tickers a optimizar. Por defecto toma todos los activos de la cartera.",
    )
    use_ledoit_wolf: bool = Field(
        default=True,
        description="Si es True, aplica contracción de Ledoit-Wolf para garantizar matrices no singulares y definidas positivas.",
    )
    confidence_level: float = Field(
        default=0.95,
        ge=0.5,
        lt=1.0,
        description="Nivel de confianza para el cálculo de VaR y CVaR (ej. 0.95)",
    )


class OptimizationResult(BaseModel):
    """Resultado canónico del motor de optimización de carteras."""

    model_config = ConfigDict(frozen=True)

    portfolio_id: str = Field(description="Identificador del portafolio analizado")
    method: str = Field(description="Método de optimización ejecutado")
    weights: dict[str, float] = Field(
        description="Ponderaciones asignadas a cada ticker (suman 1.0, long-only)"
    )
    expected_annual_volatility: float = Field(
        description="Volatilidad anualizada estimada del portafolio optimizado"
    )
    risk_contributions: dict[str, float] | None = Field(
        default=None,
        description="Contribución porcentual de cada activo al riesgo total de la cartera (suman 1.0)",
    )
    diversification_ratio: float | None = Field(
        default=None,
        description="Ratio de diversificación de Choueifaty (DR > 1.0 implica diversificación no nula)",
    )
    tail_metrics: TailRiskMetrics | None = Field(
        default=None,
        description="Evaluación de riesgo de cola de la cartera con las nuevas ponderaciones",
    )
    returns_source: Literal[
        "USER_SUPPLIED",
        "SYNTHETIC_RETURNS",
        "PARTIAL_SYNTHETIC_TAIL",
        "NONE",
    ] = Field(
        default="SYNTHETIC_RETURNS",
        description="Origen de los insumos cuantitativos utilizados en la optimización",
    )
    is_simulated_data: bool = Field(
        default=True,
        description="Indica si los pesos o el riesgo de cola dependen de retornos simulados",
    )
    simulation_notice: str | None = Field(
        default=OPTIMIZATION_SYNTHETIC_NOTICE,
        description="Aviso explícito cuando la optimización utiliza retornos simulados",
    )
