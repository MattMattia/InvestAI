import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

import numpy as np
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db_session, require_trader_or_admin
from app.domain.models.asset import (
    FIXED_INCOME_ASSET_TYPES,
    classify_byma_instrument,
    normalize_asset_type,
)
from app.domain.rules.rebalancing import (
    RebalancePlan,
    TargetAllocation,
    ToleranceBandRebalancer,
)
from app.domain.services.market_data_provider import (
    PublicMarket10YProvider,
    compute_10y_covariance_and_expected_returns,
)
from app.domain.services.order_settlement import resolve_settlement_currency
from app.models.asset import AssetModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.user import UserModel
from app.schemas.decimal_types import MAX_EXACT_ABS
from app.schemas.risk import (
    REBALANCE_SIMULATION_NOTICE,
    RebalanceOrderResponse,
    RebalancePlanResponse,
    RebalanceRequest,
)
from app.services.idempotency_service import (
    claim_idempotency_key,
    finalize_idempotency_record,
    hash_rebalance_request,
)
from app.services.portfolio_service import (
    FX_UNAVAILABLE_DETAIL,
    get_user_portfolio_or_404,
    valuate_portfolio_model,
)

router = APIRouter()

_TWO_DP = Decimal("0.01")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
_SIMULATED_QUANT_STRATEGIES = frozenset(
    {"CONSERVATIVE_MIN_VARIANCE", "MODERATE_RISK_PARITY", "AGGRESSIVE_MAX_SHARPE"}
)

RebalanceReturnsSource = Literal[
    "SIMULATED_10Y_FACTOR_MODEL",
    "CUSTOM_TARGETS",
    "EQUAL_WEIGHT",
    "SINGLE_ASSET",
]


def _rebalance_simulation_provenance(
    *,
    use_quant_strategy: bool,
    strategy_used: str,
    holdings_count: int,
) -> tuple[RebalanceReturnsSource, bool, str | None]:
    """Classify whether rebalance target weights depend on simulated factor-model returns (OBS-G1-05)."""
    if not use_quant_strategy:
        return "CUSTOM_TARGETS", False, None
    if strategy_used in _SIMULATED_QUANT_STRATEGIES and holdings_count >= 2:
        return "SIMULATED_10Y_FACTOR_MODEL", True, REBALANCE_SIMULATION_NOTICE
    if strategy_used == "SINGLE_ASSET":
        return "SINGLE_ASSET", False, None
    return "EQUAL_WEIGHT", False, None


def compute_10y_optimal_strategy_weights(
    tickers: list[str],
    strategy_code: str,
    investor_profile: str = "MODERATE",
) -> tuple[str, dict[str, float], list[dict[str, Any]]]:
    r"""
    Calcula las ponderaciones objetivo óptimas (W_target, suma = 100.0%) sobre la
    Matriz de Covarianza Empírica de 10 Años (\Sigma_{10Y}) y los indicadores
    fundamentales/renta fija de cada activo, diferenciando matemáticamente los perfiles:
    - CONSERVATIVE / MIN_VARIANCE: Minimización de Varianza Global + Calidad Defensiva / Renta Fija
    - MODERATE / RISK_PARITY: Paridad de Riesgo Convexa (Spinu) ponderada por Sharpe 10Y y ROE/TIR
    - AGGRESSIVE / MAX_SHARPE: Optimización Media-Varianza (Markowitz Max-Sharpe) + Crecimiento 10Y (CAGR + ROE)
    - EQUAL_WEIGHT: Equiponderación 1/N
    """
    n = len(tickers)
    if n == 0:
        return "EQUAL_WEIGHT", {}, []

    cov_10y, mu_vec, meta_list = compute_10y_covariance_and_expected_returns(tickers)
    if n == 1:
        return "SINGLE_ASSET", {tickers[0]: 100.0}, meta_list

    raw_strat = (strategy_code or "AUTO").strip().upper()
    if raw_strat == "AUTO":
        prof = (investor_profile or "MODERATE").strip().upper()
        if prof == "CONSERVATIVE":
            resolved = "CONSERVATIVE_MIN_VARIANCE"
        elif prof == "AGGRESSIVE":
            resolved = "AGGRESSIVE_MAX_SHARPE"
        else:
            resolved = "MODERATE_RISK_PARITY"
    elif raw_strat in ("CONSERVATIVE", "MIN_VARIANCE", "CONSERVATIVE_MIN_VARIANCE"):
        resolved = "CONSERVATIVE_MIN_VARIANCE"
    elif raw_strat in ("MODERATE", "RISK_PARITY", "MODERATE_RISK_PARITY"):
        resolved = "MODERATE_RISK_PARITY"
    elif raw_strat in ("AGGRESSIVE", "MAX_SHARPE", "AGGRESSIVE_MAX_SHARPE"):
        resolved = "AGGRESSIVE_MAX_SHARPE"
    else:
        resolved = "EQUAL_WEIGHT"

    if resolved == "EQUAL_WEIGHT":
        raw_w = np.ones(n, dtype=float) / float(n)

    elif resolved == "CONSERVATIVE_MIN_VARIANCE":
        inv_cov = np.linalg.pinv(cov_10y)
        ones = np.ones(n, dtype=float)
        mv_scores = inv_cov @ ones
        mv_scores = np.maximum(mv_scores, 0.05)

        defensive_scores = np.zeros(n, dtype=float)
        for i, m in enumerate(meta_list):
            sigma = max(0.10, float(m.get("volatility_annualized", 0.30)))
            mdd = max(0.10, float(m.get("max_drawdown", 0.35)))
            beta = max(0.30, float(m.get("beta_market", 1.0)))
            is_fixed_income = normalize_asset_type(m.get("asset_type")) in FIXED_INCOME_ASSET_TYPES
            type_bonus = 1.65 if is_fixed_income else (1.25 if beta < 0.95 else 0.75)
            defensive_scores[i] = (1.0 / (sigma * sigma)) * (1.0 / mdd) * (1.0 / beta) * type_bonus

        mv_norm = mv_scores / np.sum(mv_scores)
        def_norm = defensive_scores / np.sum(defensive_scores)
        raw_w = 0.55 * mv_norm + 0.45 * def_norm

    elif resolved == "MODERATE_RISK_PARITY":
        budgets = np.zeros(n, dtype=float)
        for i, m in enumerate(meta_list):
            sharpe = max(0.15, float(m.get("sharpe_ratio", 0.40)))
            mu_q = max(0.08, float(m.get("composite_quant_return", 0.14)))
            budgets[i] = math.sqrt(sharpe * mu_q)
        budgets = budgets / np.sum(budgets)

        x = 1.0 / np.sqrt(np.maximum(np.diag(cov_10y), 1e-4))
        for _ in range(80):
            marginal = cov_10y @ x
            marginal = np.maximum(marginal, 1e-6)
            x = 0.5 * x + 0.5 * (budgets / marginal)
        raw_w = x / np.sum(x)

    else:
        rf = 0.045
        excess_mu = np.maximum(mu_vec - rf, 0.02)
        inv_cov = np.linalg.pinv(cov_10y)
        tangency = inv_cov @ excess_mu
        tangency = np.maximum(tangency, 0.02)

        growth_scores = np.zeros(n, dtype=float)
        for i, m in enumerate(meta_list):
            cagr = max(0.05, float(m.get("cagr_annualized", 0.14)))
            sharpe = max(0.15, float(m.get("sharpe_ratio", 0.40)))
            roe = max(8.0, float(m.get("roe_pct") or 16.0)) / 100.0
            is_fixed_income = normalize_asset_type(m.get("asset_type")) in FIXED_INCOME_ASSET_TYPES
            growth_multiplier = 0.55 if is_fixed_income else 1.35
            growth_scores[i] = (
                (cagr**1.5) * sharpe * (1.0 + 0.6 * min(1.0, roe)) * growth_multiplier
            )

        tan_norm = tangency / np.sum(tangency)
        gro_norm = growth_scores / np.sum(growth_scores)
        raw_w = 0.50 * tan_norm + 0.50 * gro_norm

    min_floor = min(0.04, 0.5 / float(n))
    clipped = np.clip(raw_w, min_floor, 0.65)
    norm_w = (clipped / np.sum(clipped)) * 100.0
    rounded_w = [round(float(val), 2) for val in norm_w]
    diff = round(100.0 - sum(rounded_w), 2)
    max_idx = int(np.argmax(rounded_w))
    rounded_w[max_idx] = round(rounded_w[max_idx] + diff, 2)

    weights_map = {tickers[i]: rounded_w[i] for i in range(n)}
    return resolved, weights_map, meta_list


@router.post(
    "/{id}/rebalance", response_model=RebalancePlanResponse, status_code=status.HTTP_200_OK
)
async def generate_portfolio_rebalance(
    id: str,
    payload: RebalanceRequest,
    current_user: Annotated[UserModel, Depends(require_trader_or_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session, scope="function")],
    dry_run: bool = Query(
        default=False,
        description="Si es True, simula el plan de rebalanceo sin persistir órdenes pendientes en la base de datos.",
    ),
    idempotency_key: Annotated[
        str | None, Header(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ] = None,
) -> RebalancePlanResponse:
    """
    Executes the deterministic Tolerance-Band Rebalancer against target allocations
    or computes 10-year quantitative optimal target weights (Min-Variance, Risk Parity,
    Max-Sharpe, or Equal-Weight) when a strategy is specified.
    """
    claim_record_id: str | None = None
    if not dry_run:
        await PublicMarket10YProvider.sync_shared_state_if_stale()
        portfolio_model = await get_user_portfolio_or_404(id, current_user, db, for_update=True)
        if idempotency_key is not None:
            claim = await claim_idempotency_key(
                db,
                user_id=str(current_user.id),
                organization_id=portfolio_model.organization_id,
                scope="portfolios.rebalance",
                idempotency_key=idempotency_key,
                request_hash=hash_rebalance_request(portfolio_model.id, payload),
            )
            if claim.is_replay:
                return RebalancePlanResponse.model_validate(claim.replayed_payload)
            claim_record_id = claim.record_id
    else:
        portfolio_model = await get_user_portfolio_or_404(id, current_user, db)
    if not dry_run and (payload.custom_prices is not None or payload.fx_ccl is not None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "custom_prices y fx_ccl solo se admiten con dry_run=true "
                "para simulaciones diagnósticas."
            ),
        )
    valuation = valuate_portfolio_model(
        portfolio_model,
        fx_ccl_override=payload.fx_ccl,
        custom_prices=payload.custom_prices,
    )
    if valuation.valuation_status == "FX_UNAVAILABLE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=FX_UNAVAILABLE_DETAIL,
        )

    domain_portfolio = valuation.valued_portfolio
    effective_fx = valuation.fx_ccl_used if valuation.fx_ccl_used is not None else Decimal("1")

    holdings_tickers = [h.asset.ticker for h in domain_portfolio.holdings]
    _, _, meta_list = compute_10y_covariance_and_expected_returns(holdings_tickers)
    meta_by_ticker = {m["ticker"]: m for m in meta_list}

    use_quant_strategy = bool(payload.strategy) or payload.targets is None
    if not use_quant_strategy and payload.targets is not None and len(payload.targets) == 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Target allocations cannot be empty.",
        )

    if use_quant_strategy:
        strategy_used, weights_map, _ = compute_10y_optimal_strategy_weights(
            tickers=holdings_tickers,
            strategy_code=payload.strategy or "AUTO",
            investor_profile=getattr(portfolio_model, "investor_profile", None)
            or current_user.investor_profile
            or "MODERATE",
        )
        domain_targets: list[TargetAllocation] = [
            TargetAllocation(
                ticker=t_sym,
                target_weight=Decimal(
                    str(weights_map.get(t_sym, round(100.0 / max(1, len(holdings_tickers)), 2)))
                ).quantize(_TWO_DP, rounding=ROUND_HALF_UP),
                tolerance_band=payload.tolerance_band,
            )
            for t_sym in holdings_tickers
        ]
    else:
        strategy_used = "CUSTOM_TARGETS"
        domain_targets = [
            TargetAllocation(
                ticker=t.ticker,
                target_weight=t.target_weight,
                tolerance_band=t.tolerance_band
                if t.tolerance_band is not None
                else payload.tolerance_band,
            )
            for t in (payload.targets or [])
        ]

    returns_source, is_simulated_data, simulation_notice = _rebalance_simulation_provenance(
        use_quant_strategy=use_quant_strategy,
        strategy_used=strategy_used,
        holdings_count=len(holdings_tickers),
    )

    # Resolve DB metadata (currency, price_unit) for targets not currently held
    asset_metadata: dict[str, tuple[str, int]] = {}
    held_tickers = {hv.ticker for hv in valuation.holdings}
    unheld_target_tickers = {
        t.ticker.strip().upper()
        for t in domain_targets
        if t.ticker.strip().upper() not in held_tickers
    }
    if unheld_target_tickers:
        asset_rows = await db.execute(
            select(AssetModel.ticker, AssetModel.currency, AssetModel.price_unit).where(
                AssetModel.ticker.in_(unheld_target_tickers)
            )
        )
        for t_code, t_curr, t_unit in asset_rows.all():
            if t_code:
                norm_t = str(t_code).strip().upper()
                unit_val = int(t_unit) if t_unit in (1, 100) else 1
                asset_metadata[norm_t] = (str(t_curr or "ARS"), unit_val)

    if valuation.fx_ccl_used is None:
        # Sizing a trade in the other currency needs a real CCL, even if holdings share one
        currencies = {hv.currency for hv in valuation.holdings}
        if domain_portfolio.cash_balance_ars > _ZERO:
            currencies.add("ARS")
        if domain_portfolio.cash_balance_usd > _ZERO:
            currencies.add("USD")
        for target in domain_targets:
            symbol = target.ticker.strip().upper()
            if symbol not in held_tickers:
                inferred_curr = (
                    asset_metadata[symbol][0]
                    if symbol in asset_metadata
                    else classify_byma_instrument(symbol).currency.value
                )
                settles_in_usd = resolve_settlement_currency(symbol, inferred_curr) == "USD"
                currencies.add("USD" if settles_in_usd else "ARS")
        if len(currencies) > 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=FX_UNAVAILABLE_DETAIL,
            )

    if not domain_targets:
        empty_response = RebalancePlanResponse(
            portfolio_id=portfolio_model.id,
            strategy_used=strategy_used,
            asset_metrics=[],
            orders=[],
            total_buy_amount=Decimal("0.00"),
            total_sell_amount=Decimal("0.00"),
            net_cash_flow=Decimal("0.00"),
            available_cash=domain_portfolio.cash_balance_ars,
            is_liquidity_sufficient=True,
            liquidity_warning=None,
            returns_source=returns_source,
            is_simulated_data=is_simulated_data,
            simulation_notice=simulation_notice,
        )
        if claim_record_id is not None:
            await finalize_idempotency_record(
                db,
                record_id=claim_record_id,
                status_code=status.HTTP_200_OK,
                payload=empty_response,
            )
        return empty_response

    real_quotes = PublicMarket10YProvider.real_quotes_for_valuation()
    scale_warning_tickers = {hv.ticker for hv in valuation.holdings if hv.scale_warning}
    weight_by_ticker = {hv.ticker: hv.weight_pct for hv in valuation.holdings}

    plan: RebalancePlan = ToleranceBandRebalancer.generate_plan(
        portfolio=domain_portfolio,
        targets=domain_targets,
        prices=payload.custom_prices if dry_run else None,
        fx_ccl=effective_fx,
        include_hold=payload.include_hold,
        real_quotes=real_quotes,
        scale_warning_tickers=scale_warning_tickers,
        asset_metadata=asset_metadata,
        current_weights_override=weight_by_ticker,
    )

    for order in plan.orders:
        if abs(order.delta_amount) >= MAX_EXACT_ABS or abs(order.price_used) >= MAX_EXACT_ABS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"El monto calculado para '{order.ticker}' excede el límite permitido "
                    f"(< {MAX_EXACT_ABS})."
                ),
            )

    target_map = {t.ticker: float(t.target_weight) for t in domain_targets}

    enriched_metrics: list[dict[str, Any]] = []
    for h in domain_portfolio.holdings:
        t_sym = h.asset.ticker
        m_info = dict(meta_by_ticker.get(t_sym) or {})
        curr_w_dec = weight_by_ticker.get(t_sym) or Decimal("0.00")
        curr_w = float(curr_w_dec)
        m_info["current_weight"] = curr_w
        m_info["target_weight"] = round(target_map.get(t_sym, curr_w), 2)
        enriched_metrics.append(m_info)

    if not dry_run:
        for order in plan.orders:
            if not order.is_executable:
                continue
            order_model = RebalanceOrderModel(
                portfolio_id=portfolio_model.id,
                ticker=order.ticker,
                side=order.side.value,
                currency=order.currency,
                order_type="MARKET",
                limit_price=None,
                current_weight=order.current_weight,
                target_weight=order.target_weight,
                delta_amount=order.delta_amount,
                estimated_shares=order.estimated_shares,
                price_used=order.price_used,
                status="PENDING",
                justification=f"[{strategy_used}] {order.justification}"
                if use_quant_strategy
                else order.justification,
            )
            db.add(order_model)

        await db.flush()

    response_dto = RebalancePlanResponse(
        portfolio_id=portfolio_model.id,
        strategy_used=strategy_used,
        asset_metrics=enriched_metrics,
        orders=[
            RebalanceOrderResponse(
                ticker=o.ticker,
                side=o.side.value,
                currency=o.currency,
                price_unit=o.price_unit,
                is_executable=o.is_executable,
                price_freshness=o.price_freshness,
                current_weight=o.current_weight,
                target_weight=o.target_weight,
                delta_weight=o.delta_weight,
                delta_amount=o.delta_amount,
                estimated_shares=o.estimated_shares,
                price_used=o.price_used,
                justification=f"[{strategy_used}] {o.justification}"
                if use_quant_strategy
                else o.justification,
            )
            for o in plan.orders
        ],
        total_buy_amount=plan.total_buy_amount,
        total_sell_amount=plan.total_sell_amount,
        net_cash_flow=plan.net_cash_flow,
        available_cash=plan.available_cash,
        is_liquidity_sufficient=plan.is_liquidity_sufficient,
        liquidity_warning=plan.liquidity_warning,
        returns_source=returns_source,
        is_simulated_data=is_simulated_data,
        simulation_notice=simulation_notice,
    )

    if claim_record_id is not None:
        await finalize_idempotency_record(
            db,
            record_id=claim_record_id,
            status_code=status.HTTP_200_OK,
            payload=response_dto,
        )

    return response_dto
