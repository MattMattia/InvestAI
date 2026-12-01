from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.domain.models.asset import AssetType
from app.domain.models.portfolio import InvestorProfile, Portfolio
from app.domain.rules.base import BaseRiskRule, RuleResult, Severity

_Q2 = Decimal("0.01")


def _to_dec(val: Decimal | float | int) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def _q2_float(val: Decimal) -> float:
    return float(val.quantize(_Q2, rounding=ROUND_HALF_UP))


class MinFixedIncomeAllocationRule(BaseRiskRule):
    """
    Deterministic rule evaluating that the portfolio maintains a minimum allocation floor in Fixed Income
    instruments (Bonds, Sovereign debt, Corporate ONs, Treasury bills) according to the investor's risk profile (F1.6).
    """

    rule_id = "RULE_FI_001"
    rule_name = "Piso Mínimo de Asignación en Renta Fija"
    description = "Verifica que la cartera mantenga el porcentaje mínimo exigido en instrumentos de renta fija según el perfil de tolerancia al riesgo."

    PROFILE_MIN_FLOOR: dict[InvestorProfile, Decimal] = {
        InvestorProfile.CONSERVATIVE: Decimal("60.0"),  # Mínimo 60% en renta fija
        InvestorProfile.MODERATE: Decimal("25.0"),  # Mínimo 25% en renta fija
        InvestorProfile.AGGRESSIVE: Decimal("0.0"),  # Sin piso obligatorio (0%)
    }

    def __init__(self, default_min_pct: Decimal | float | None = None) -> None:
        self.default_min_pct = _to_dec(default_min_pct) if default_min_pct is not None else None

    def evaluate(
        self,
        portfolio: Portfolio,
        context: dict[str, Any] | None = None,
    ) -> list[RuleResult]:
        ctx = context or {}
        fx_ccl = _to_dec(ctx.get("fx_ccl", Decimal("1")))

        raw_min = ctx.get(
            "min_fixed_income_pct",
            self.default_min_pct
            if self.default_min_pct is not None
            else self.PROFILE_MIN_FLOOR.get(portfolio.investor_profile, Decimal("25.0")),
        )
        min_required_pct = _to_dec(raw_min)

        allocations = portfolio.get_asset_type_allocation(fx_ccl=fx_ccl)
        current_fi_pct = (
            allocations.get(AssetType.BOND_SOVEREIGN, Decimal("0"))
            + allocations.get(AssetType.BOND_CORPORATE, Decimal("0"))
            + allocations.get(AssetType.TREASURY_BILL, Decimal("0"))
        ).quantize(_Q2, rounding=ROUND_HALF_UP)

        if min_required_pct <= Decimal("0"):
            return [
                RuleResult(
                    rule_id=self.rule_id,
                    rule_name=self.rule_name,
                    passed=True,
                    severity=Severity.INFO,
                    message=f"Perfil '{portfolio.investor_profile.value}' no exige un piso obligatorio de Renta Fija (Actual: {current_fi_pct:.2f}%).",
                    details={
                        "current_fixed_income_pct": _q2_float(current_fi_pct),
                        "min_required_pct": _q2_float(min_required_pct),
                    },
                )
            ]

        if current_fi_pct < min_required_pct:
            deficit_pct = (min_required_pct - current_fi_pct).quantize(_Q2, rounding=ROUND_HALF_UP)
            is_critical = current_fi_pct < (min_required_pct * Decimal("0.5"))
            severity = Severity.CRITICAL if is_critical else Severity.WARNING

            return [
                RuleResult(
                    rule_id=self.rule_id,
                    rule_name=self.rule_name,
                    passed=False,
                    severity=severity,
                    message=(
                        f"La asignación en Renta Fija ({current_fi_pct:.2f}%) está por debajo del piso mínimo "
                        f"requerido ({min_required_pct:.2f}%) para el perfil '{portfolio.investor_profile.value}'. "
                        f"Déficit: {deficit_pct:.2f}%."
                    ),
                    details={
                        "current_fixed_income_pct": _q2_float(current_fi_pct),
                        "min_required_pct": _q2_float(min_required_pct),
                        "deficit_pct": float(deficit_pct),
                    },
                )
            ]

        return [
            RuleResult(
                rule_id=self.rule_id,
                rule_name=self.rule_name,
                passed=True,
                severity=Severity.INFO,
                message=(
                    f"Asignación en Renta Fija en cumplimiento ({current_fi_pct:.2f}% >= {min_required_pct:.2f}% requerido)."
                ),
                details={
                    "current_fixed_income_pct": _q2_float(current_fi_pct),
                    "min_required_pct": _q2_float(min_required_pct),
                },
            )
        ]
