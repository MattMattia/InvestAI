from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, get_db_session
from app.domain.rules.concentration import (
    MaxAssetConcentrationRule,
    MaxSectorConcentrationRule,
)
from app.domain.rules.data_freshness import DataFreshnessRiskRule
from app.domain.rules.engine import RiskEngine
from app.domain.rules.fixed_income import MinFixedIncomeAllocationRule
from app.domain.rules.fx_ccl import ImplicitFXDivergenceRule
from app.domain.rules.valuation import ValuationAnomalyRule
from app.models.risk_audit import RiskAuditSnapshotModel
from app.models.user import UserModel
from app.schemas.decimal_types import PositivePrice
from app.schemas.risk import (
    RiskAssessmentReportResponse,
    RiskAuditSnapshotResponse,
    RuleResultResponse,
)
from app.services.portfolio_service import (
    FX_UNAVAILABLE_DETAIL,
    get_user_portfolio_or_404,
    valuate_portfolio_model,
)

router = APIRouter()


def _to_json_primitives(obj: Any) -> Any:
    """Convert nested Decimal values to JSON-serializable floats for JSON/JSONB columns."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _to_json_primitives(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_json_primitives(v) for v in obj]
    if isinstance(obj, tuple):
        return [_to_json_primitives(v) for v in obj]
    return obj


@router.get(
    "/{id}/evaluate", response_model=RiskAssessmentReportResponse, status_code=status.HTTP_200_OK
)
async def evaluate_portfolio_risk(
    id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    fx_ccl: Annotated[
        PositivePrice | None,
        Query(description="Override diagnóstico opcional de dólar CCL"),
    ] = None,
) -> RiskAssessmentReportResponse:
    """
    Evaluates a portfolio against the full suite of deterministic risk rules:
    - Max asset & sector concentration
    - Fixed income allocation minimum
    - Valuation anomalies (PEG > 2.0, loss-making companies)
    - Implicit FX (CCL/MEP) divergence
    - Data freshness (quotes and FX)

    Persists an immutable audit snapshot into the database.
    Enforces authentication and anti-IDOR/BOLA tenant isolation.
    """
    portfolio_model = await get_user_portfolio_or_404(id, current_user, db)
    valuation = valuate_portfolio_model(portfolio_model, fx_ccl_override=fx_ccl)
    if valuation.valuation_status == "FX_UNAVAILABLE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=FX_UNAVAILABLE_DETAIL,
        )

    engine = RiskEngine(
        rules=[
            MaxAssetConcentrationRule(),
            MaxSectorConcentrationRule(),
            MinFixedIncomeAllocationRule(),
            ValuationAnomalyRule(),
            ImplicitFXDivergenceRule(),
            DataFreshnessRiskRule(),
        ]
    )

    # Omit fx_ccl on single-currency portfolios without FX so _to_dec never sees None.
    eval_context: dict[str, Any] = {
        "stale_tickers": list(valuation.stale_tickers),
        "fx_data_freshness": valuation.fx_data_freshness,
        "fx_used_for_consolidation": valuation.fx_used_for_consolidation,
    }
    if valuation.fx_ccl_used is not None:
        eval_context["fx_ccl"] = valuation.fx_ccl_used

    report = engine.evaluate(
        portfolio=valuation.valued_portfolio,
        context=eval_context,
    )

    results_payload = [
        {
            "rule_id": r.rule_id,
            "rule_name": r.rule_name,
            "severity": r.severity.value,
            "passed": r.passed,
            "message": r.message,
            "details": _to_json_primitives(r.details),
            "timestamp": r.timestamp.isoformat(),
        }
        for r in report.results
    ]

    valuation_context_payload = {
        "fx_ccl_used": float(valuation.fx_ccl_used) if valuation.fx_ccl_used is not None else None,
        "fx_data_freshness": valuation.fx_data_freshness,
        "stale_tickers": list(valuation.stale_tickers),
    }

    snapshot = RiskAuditSnapshotModel(
        portfolio_id=portfolio_model.id,
        organization_id=portfolio_model.organization_id,
        compliance_status=report.compliance_status.value,
        total_rules_evaluated=report.total_rules_evaluated,
        critical_alerts_count=report.critical_alerts_count,
        notification_status="EVALUATED",
        report_payload={
            "portfolio_id": report.portfolio_id,
            "portfolio_name": report.portfolio_name,
            "compliance_status": report.compliance_status.value,
            "total_rules_evaluated": report.total_rules_evaluated,
            "passed_rules_count": report.passed_rules_count,
            "failed_rules_count": report.failed_rules_count,
            "critical_alerts_count": report.critical_alerts_count,
            "warning_alerts_count": report.warning_alerts_count,
            "evaluated_at": report.evaluated_at.isoformat(),
            "valuation_context": valuation_context_payload,
            "results": results_payload,
        },
    )
    db.add(snapshot)
    await db.flush()

    return RiskAssessmentReportResponse(
        portfolio_id=str(report.portfolio_id),
        portfolio_name=report.portfolio_name,
        compliance_status=report.compliance_status.value,
        total_rules_evaluated=report.total_rules_evaluated,
        passed_rules_count=report.passed_rules_count,
        failed_rules_count=report.failed_rules_count,
        critical_alerts_count=report.critical_alerts_count,
        warning_alerts_count=report.warning_alerts_count,
        evaluated_at=report.evaluated_at,
        results=[
            RuleResultResponse(
                rule_id=r.rule_id,
                rule_name=r.rule_name,
                severity=r.severity.value,
                passed=r.passed,
                message=r.message,
                details=r.details,
                timestamp=r.timestamp,
            )
            for r in report.results
        ],
        snapshot_id=snapshot.id,
    )


@router.get(
    "/{id}/snapshots",
    response_model=list[RiskAuditSnapshotResponse],
    status_code=status.HTTP_200_OK,
)
async def list_portfolio_risk_snapshots(
    id: str,
    current_user: Annotated[UserModel, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
) -> list[RiskAuditSnapshotResponse]:
    """
    Retrieves immutable historical risk audit snapshots for a given portfolio.
    Enforces authentication and tenant isolation.
    """
    portfolio_model = await get_user_portfolio_or_404(id, current_user, db)
    stmt = (
        select(RiskAuditSnapshotModel)
        .where(RiskAuditSnapshotModel.portfolio_id == portfolio_model.id)
        .order_by(RiskAuditSnapshotModel.created_at.desc())
    )
    result = await db.execute(stmt)
    snapshots = result.scalars().all()
    return list(snapshots)
