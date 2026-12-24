"""
Deterministic Data Freshness Risk Rule (RULE_DATA_001, L-08b T-08b.3).

Emits WARNING when one or more portfolio positions are valued with STALE or
reference (non-real) prices, or when FX consolidation used a non-LIVE CCL rate.
"""

from __future__ import annotations

from typing import Any

from app.domain.models.portfolio import Portfolio
from app.domain.rules.base import BaseRiskRule, RuleResult, Severity


class DataFreshnessRiskRule(BaseRiskRule):
    """Deterministic check on quote freshness and FX freshness used in portfolio valuation."""

    rule_id = "RULE_DATA_001"
    rule_name = "Frescura de Cotizaciones y Tipo de Cambio"
    description = (
        "Verifica que las posiciones y el tipo de cambio CCL usados en la valuación "
        "cuenten con datos de mercado vigentes."
    )

    def evaluate(
        self,
        portfolio: Portfolio,
        context: dict[str, Any] | None = None,
    ) -> list[RuleResult]:
        ctx = context or {}
        stale_tickers: list[str] = list(ctx.get("stale_tickers") or [])
        fx_used: bool = bool(ctx.get("fx_used_for_consolidation", False))
        fx_freshness: str = str(ctx.get("fx_data_freshness", "LIVE")).strip().upper()

        fx_not_live = fx_used and fx_freshness != "LIVE"
        details: dict[str, Any] = {
            "stale_tickers": stale_tickers,
            "fx_data_freshness": fx_freshness,
            "fx_used_for_consolidation": fx_used,
        }

        if stale_tickers or fx_not_live:
            reasons: list[str] = []
            if stale_tickers:
                reasons.append(f"sin cotización real vigente en: {', '.join(stale_tickers)}")
            if fx_not_live:
                reasons.append(f"tipo de cambio CCL con frescura {fx_freshness}")
            return [
                RuleResult(
                    rule_id=self.rule_id,
                    rule_name=self.rule_name,
                    passed=False,
                    severity=Severity.WARNING,
                    message=f"Evaluación calculada con datos no vigentes ({'; '.join(reasons)}).",
                    details=details,
                )
            ]

        return [
            RuleResult(
                rule_id=self.rule_id,
                rule_name=self.rule_name,
                passed=True,
                severity=Severity.INFO,
                message="Todas las cotizaciones y el tipo de cambio aplicados están vigentes.",
                details=details,
            )
        ]
