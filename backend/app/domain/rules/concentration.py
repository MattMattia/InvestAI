from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.domain.models.portfolio import InvestorProfile, Portfolio
from app.domain.rules.base import BaseRiskRule, RuleResult, Severity

_Q2 = Decimal("0.01")


def _to_dec(val: Decimal | float | int) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def _q2_float(val: Decimal) -> float:
    return float(val.quantize(_Q2, rounding=ROUND_HALF_UP))


class MaxAssetConcentrationRule(BaseRiskRule):
    """
    Deterministic rule evaluating that no single asset exceeds the maximum concentration limit.
    Thresholds can be customized via context or derived from the investor profile.
    """

    rule_id = "RULE_CONC_001"
    rule_name = "Concentración Máxima por Activo"
    description = (
        "Evalúa que la ponderación individual de cada activo no supere el umbral máximo de riesgo."
    )

    PROFILE_LIMITS: dict[InvestorProfile, Decimal] = {
        InvestorProfile.CONSERVATIVE: Decimal("10.0"),  # Máximo 10% por activo
        InvestorProfile.MODERATE: Decimal("20.0"),  # Máximo 20% por activo
        InvestorProfile.AGGRESSIVE: Decimal("35.0"),  # Máximo 35% por activo
    }

    def __init__(self, default_max_pct: Decimal | float | None = None) -> None:
        self.default_max_pct = _to_dec(default_max_pct) if default_max_pct is not None else None

    def evaluate(
        self,
        portfolio: Portfolio,
        context: dict[str, Any] | None = None,
    ) -> list[RuleResult]:
        ctx = context or {}
        fx_ccl = _to_dec(ctx.get("fx_ccl", Decimal("1")))

        raw_limit = ctx.get(
            "max_asset_concentration_pct",
            self.default_max_pct
            if self.default_max_pct is not None
            else self.PROFILE_LIMITS.get(portfolio.investor_profile, Decimal("20.0")),
        )
        limit_pct = _to_dec(raw_limit)

        weights = portfolio.get_holding_weights(fx_ccl=fx_ccl)
        results: list[RuleResult] = []

        if not weights:
            results.append(
                RuleResult(
                    rule_id=self.rule_id,
                    rule_name=self.rule_name,
                    passed=True,
                    severity=Severity.INFO,
                    message="El portafolio no posee tenencias registradas.",
                    details={"limit_pct": float(limit_pct), "holdings_count": 0},
                )
            )
            return results

        for ticker, weight in weights.items():
            if weight > limit_pct:
                is_critical = weight >= (limit_pct * Decimal("1.3"))
                severity = Severity.CRITICAL if is_critical else Severity.WARNING
                excess = (weight - limit_pct).quantize(_Q2, rounding=ROUND_HALF_UP)
                results.append(
                    RuleResult(
                        rule_id=self.rule_id,
                        rule_name=self.rule_name,
                        passed=False,
                        severity=severity,
                        message=(
                            f"El activo '{ticker}' representa el {weight:.2f}% de la cartera, "
                            f"superando el límite máximo permitido del {limit_pct:.2f}%."
                        ),
                        details={
                            "ticker": ticker,
                            "current_weight_pct": _q2_float(weight),
                            "max_allowed_pct": _q2_float(limit_pct),
                            "excess_pct": float(excess),
                        },
                    )
                )
            else:
                results.append(
                    RuleResult(
                        rule_id=self.rule_id,
                        rule_name=self.rule_name,
                        passed=True,
                        severity=Severity.INFO,
                        message=f"El activo '{ticker}' ({weight:.2f}%) se encuentra dentro del límite ({limit_pct:.2f}%).",
                        details={
                            "ticker": ticker,
                            "current_weight_pct": _q2_float(weight),
                            "max_allowed_pct": _q2_float(limit_pct),
                        },
                    )
                )

        return results


class MaxSectorConcentrationRule(BaseRiskRule):
    """
    Deterministic rule evaluating that no economic sector exceeds the maximum concentration limit.
    """

    rule_id = "RULE_CONC_002"
    rule_name = "Concentración Máxima por Sector"
    description = "Evalúa que la exposición agrupada por sector económico no sobrepase el umbral de diversificación."

    PROFILE_LIMITS: dict[InvestorProfile, Decimal] = {
        InvestorProfile.CONSERVATIVE: Decimal("25.0"),  # Máximo 25% por sector
        InvestorProfile.MODERATE: Decimal("40.0"),  # Máximo 40% por sector
        InvestorProfile.AGGRESSIVE: Decimal("60.0"),  # Máximo 60% por sector
    }

    def __init__(self, default_max_pct: Decimal | float | None = None) -> None:
        self.default_max_pct = _to_dec(default_max_pct) if default_max_pct is not None else None

    def evaluate(
        self,
        portfolio: Portfolio,
        context: dict[str, Any] | None = None,
    ) -> list[RuleResult]:
        ctx = context or {}
        fx_ccl = _to_dec(ctx.get("fx_ccl", Decimal("1")))

        raw_limit = ctx.get(
            "max_sector_concentration_pct",
            self.default_max_pct
            if self.default_max_pct is not None
            else self.PROFILE_LIMITS.get(portfolio.investor_profile, Decimal("40.0")),
        )
        limit_pct = _to_dec(raw_limit)

        allocations = portfolio.get_sector_allocation(fx_ccl=fx_ccl)
        results: list[RuleResult] = []

        if not allocations:
            results.append(
                RuleResult(
                    rule_id=self.rule_id,
                    rule_name=self.rule_name,
                    passed=True,
                    severity=Severity.INFO,
                    message="No hay sectores computables en el portafolio.",
                    details={"limit_pct": float(limit_pct)},
                )
            )
            return results

        for sector, weight in allocations.items():
            sector_name = sector.value if hasattr(sector, "value") else str(sector)
            if weight > limit_pct:
                is_critical = weight >= (limit_pct * Decimal("1.25"))
                severity = Severity.CRITICAL if is_critical else Severity.WARNING
                excess = (weight - limit_pct).quantize(_Q2, rounding=ROUND_HALF_UP)
                results.append(
                    RuleResult(
                        rule_id=self.rule_id,
                        rule_name=self.rule_name,
                        passed=False,
                        severity=severity,
                        message=(
                            f"La exposición al sector '{sector_name}' es del {weight:.2f}%, "
                            f"excediendo el límite permitido del {limit_pct:.2f}%."
                        ),
                        details={
                            "sector": sector_name,
                            "current_weight_pct": _q2_float(weight),
                            "max_allowed_pct": _q2_float(limit_pct),
                            "excess_pct": float(excess),
                        },
                    )
                )
            else:
                results.append(
                    RuleResult(
                        rule_id=self.rule_id,
                        rule_name=self.rule_name,
                        passed=True,
                        severity=Severity.INFO,
                        message=f"Sector '{sector_name}' ({weight:.2f}%) en cumplimiento con el límite ({limit_pct:.2f}%).",
                        details={
                            "sector": sector_name,
                            "current_weight_pct": _q2_float(weight),
                            "max_allowed_pct": _q2_float(limit_pct),
                        },
                    )
                )

        return results
