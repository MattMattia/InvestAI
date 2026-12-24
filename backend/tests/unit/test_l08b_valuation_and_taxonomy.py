"""
Unit and property-based (Hypothesis) tests for L-08b T-08b.3:
unified valuation, BYMA quote unit (price_unit), canonical taxonomy,
DataFreshnessRiskRule, order settlement with price_unit, and broker import scale detection.
"""

from __future__ import annotations

from decimal import Decimal

from app.domain.models.asset import (
    Asset,
    AssetType,
    Sector,
    classify_byma_instrument,
    gross_amount,
    normalize_asset_type,
    normalize_sector,
)
from app.domain.models.fx import Currency
from app.domain.models.portfolio import Holding, InvestorProfile, Portfolio
from app.domain.rules.concentration import (
    MaxAssetConcentrationRule,
    MaxSectorConcentrationRule,
)
from app.domain.rules.data_freshness import DataFreshnessRiskRule
from app.domain.rules.engine import ComplianceStatus, RiskEngine
from app.domain.rules.fixed_income import MinFixedIncomeAllocationRule
from app.domain.rules.rebalancing import TargetAllocation, ToleranceBandRebalancer
from app.domain.services.order_settlement import (
    USD_NATIVE_TICKERS,
    resolve_settlement_currency,
    settle_order,
)
from app.domain.services.portfolio_valuation import (
    FXSnapshot,
    RealQuote,
    normalize_imported_bond_prices,
    valuate_portfolio,
)
from hypothesis import given, settings
from hypothesis import strategies as st


# ---------------------------------------------------------------------------
# Criterion 1: Mixed ARS/USD Portfolio Exact Valuation
# ---------------------------------------------------------------------------
def test_criterion_1_mixed_ars_usd_portfolio_exact_valuation() -> None:
    ggal = Asset(
        ticker="GGAL",
        name="Grupo Financiero Galicia",
        asset_type=AssetType.EQUITY,
        currency=Currency.ARS,
        sector=Sector.FINANCIAL_SERVICES,
        price_unit=1,
    )
    al30d = Asset(
        ticker="AL30D",
        name="Bono AL30D",
        asset_type=AssetType.BOND_SOVEREIGN,
        currency=Currency.USD,
        sector=Sector.GOVERNMENT,
        price_unit=100,
    )
    portfolio = Portfolio(
        id="pf-c1",
        name="Mixta C1",
        investor_profile=InvestorProfile.MODERATE,
        cash_balance_ars=Decimal("100000.00"),
        cash_balance_usd=Decimal("200.00"),
        holdings=[
            Holding(
                asset=ggal,
                quantity=Decimal("10"),
                average_buy_price=Decimal("6000.00"),
                current_price=Decimal("6000.00"),
                currency=Currency.ARS,
            ),
            Holding(
                asset=al30d,
                quantity=Decimal("1000"),
                average_buy_price=Decimal("65.00"),
                current_price=Decimal("68.45"),
                currency=Currency.USD,
            ),
        ],
    )
    real_quotes = {
        "GGAL": RealQuote(price=Decimal("6500.00"), freshness="LIVE"),
    }
    fx_snapshot = FXSnapshot(ccl=Decimal("1750.00"), freshness="LIVE")

    val = valuate_portfolio(portfolio, real_quotes, fx_snapshot)

    by_ticker = {h.ticker: h for h in val.holdings}
    assert by_ticker["GGAL"].current_price == Decimal("6500.00")
    assert by_ticker["GGAL"].price_is_real is True
    assert by_ticker["GGAL"].price_freshness == "LIVE"
    assert by_ticker["GGAL"].market_value_native == Decimal("65000.00")
    assert by_ticker["GGAL"].market_value_ars == Decimal("65000.00")

    assert by_ticker["AL30D"].current_price == Decimal("68.45")
    assert by_ticker["AL30D"].price_is_real is False
    assert by_ticker["AL30D"].price_freshness == "STALE"
    assert by_ticker["AL30D"].price_unit == 100
    assert by_ticker["AL30D"].market_value_native == Decimal("684.50")
    assert by_ticker["AL30D"].total_cost_native == Decimal("650.00")
    assert by_ticker["AL30D"].unrealized_pnl_native == Decimal("34.50")
    assert by_ticker["AL30D"].market_value_usd == Decimal("684.50")
    assert by_ticker["AL30D"].market_value_ars == Decimal("1197875.00")

    assert val.total_market_value_ars == Decimal("1712875.00")
    assert val.total_market_value_usd == Decimal("978.79")
    assert val.total_cost_ars == Decimal("1197500.00")
    assert val.unrealized_pnl_ars == Decimal("65375.00")
    assert val.unrealized_pnl_pct == Decimal("5.46")
    assert val.subtotal_ars == Decimal("165000.00")
    assert val.subtotal_usd == Decimal("884.50")
    assert val.fx_ccl_used == Decimal("1750.00")
    assert val.fx_data_freshness == "LIVE"
    assert val.stale_tickers == ["AL30D"]
    assert val.valuation_status == "PARTIAL_STALE"


# ---------------------------------------------------------------------------
# Criterion 2: 100% Bond Portfolio Risk Evaluation
# ---------------------------------------------------------------------------
def test_criterion_2_100pct_bonds_valuation_and_risk_rules() -> None:
    al30 = Asset(
        ticker="AL30",
        name="Bono AL30",
        asset_type=AssetType.BOND_SOVEREIGN,
        currency=Currency.ARS,
        sector=Sector.GOVERNMENT,
        price_unit=100,
    )
    gd30d = Asset(
        ticker="GD30D",
        name="Bono GD30D",
        asset_type=AssetType.BOND_SOVEREIGN,
        currency=Currency.USD,
        sector=Sector.GOVERNMENT,
        price_unit=100,
    )
    portfolio = Portfolio(
        id="pf-c2",
        name="100% Bonos",
        investor_profile=InvestorProfile.MODERATE,
        cash_balance_ars=Decimal("0"),
        cash_balance_usd=Decimal("0"),
        holdings=[
            Holding(
                asset=al30,
                quantity=Decimal("5000"),
                average_buy_price=Decimal("80000.00"),
                current_price=Decimal("83870.00"),
                currency=Currency.ARS,
            ),
            Holding(
                asset=gd30d,
                quantity=Decimal("2000"),
                average_buy_price=Decimal("68.00"),
                current_price=Decimal("70.10"),
                currency=Currency.USD,
            ),
        ],
    )
    fx_snapshot = FXSnapshot(ccl=Decimal("1750.00"), freshness="LIVE")
    val = valuate_portfolio(portfolio, {}, fx_snapshot)

    by_ticker = {h.ticker: h for h in val.holdings}
    assert by_ticker["AL30"].market_value_ars == Decimal("4193500.00")
    assert by_ticker["GD30D"].market_value_ars == Decimal("2453500.00")
    assert val.total_market_value_ars == Decimal("6647000.00")
    assert by_ticker["AL30"].weight_pct == Decimal("63.09")
    assert by_ticker["GD30D"].weight_pct == Decimal("36.91")

    engine = RiskEngine(
        rules=[
            MaxAssetConcentrationRule(),
            MaxSectorConcentrationRule(),
            MinFixedIncomeAllocationRule(),
            DataFreshnessRiskRule(),
        ]
    )
    report = engine.evaluate(
        portfolio=val.valued_portfolio,
        context={
            "fx_ccl": val.fx_ccl_used,
            "stale_tickers": val.stale_tickers,
            "fx_data_freshness": val.fx_data_freshness,
            "fx_used_for_consolidation": val.fx_used_for_consolidation,
        },
    )

    fi_rule = next(r for r in report.results if r.rule_id == "RULE_FI_001")
    assert fi_rule.passed is True
    assert fi_rule.details["current_fixed_income_pct"] == 100.0

    sec_rule = next(r for r in report.results if r.rule_id == "RULE_CONC_002")
    assert sec_rule.details["sector"] == "GOVERNMENT"
    assert sec_rule.details["current_weight_pct"] == 100.0
    assert sec_rule.passed is False

    data_rule = next(r for r in report.results if r.rule_id == "RULE_DATA_001")
    assert data_rule.passed is False
    assert data_rule.severity.value == "WARNING"
    assert data_rule.details["stale_tickers"] == ["AL30", "GD30D"]

    assert report.compliance_status == ComplianceStatus.NON_COMPLIANT


# ---------------------------------------------------------------------------
# Criterion 3: Missing Real FX (Mixed vs Single-Currency)
# ---------------------------------------------------------------------------
def test_criterion_3_missing_fx_mixed_and_single_currency() -> None:
    ggal = Asset(
        "GGAL", "Galicia", AssetType.EQUITY, Currency.ARS, Sector.FINANCIAL_SERVICES, price_unit=1
    )
    al30d = Asset(
        "AL30D", "AL30D", AssetType.BOND_SOVEREIGN, Currency.USD, Sector.GOVERNMENT, price_unit=100
    )
    mixed = Portfolio(
        id="pf-c3",
        name="Mixta Sin FX",
        cash_balance_ars=Decimal("100000.00"),
        cash_balance_usd=Decimal("200.00"),
        holdings=[
            Holding(ggal, Decimal("10"), Decimal("6000.00"), Decimal("6000.00"), Currency.ARS),
            Holding(al30d, Decimal("1000"), Decimal("65.00"), Decimal("68.45"), Currency.USD),
        ],
    )
    real_quotes = {"GGAL": RealQuote(price=Decimal("6500.00"), freshness="LIVE")}
    no_fx = FXSnapshot(ccl=None, freshness="STALE")

    val_mixed = valuate_portfolio(mixed, real_quotes, no_fx)
    assert val_mixed.valuation_status == "FX_UNAVAILABLE"
    assert val_mixed.total_market_value_ars is None
    assert val_mixed.total_market_value_usd is None
    assert val_mixed.total_cost_ars is None
    assert val_mixed.unrealized_pnl_ars is None
    assert val_mixed.unrealized_pnl_pct is None
    assert val_mixed.fx_ccl_used is None
    assert val_mixed.subtotal_ars == Decimal("165000.00")
    assert val_mixed.subtotal_usd == Decimal("884.50")
    assert all(h.weight_pct is None for h in val_mixed.holdings)

    ars_only = Portfolio(
        id="pf-ars",
        name="Solo ARS",
        cash_balance_ars=Decimal("100000.00"),
        cash_balance_usd=Decimal("0"),
        holdings=[
            Holding(ggal, Decimal("10"), Decimal("6000.00"), Decimal("6000.00"), Currency.ARS)
        ],
    )
    val_ars = valuate_portfolio(ars_only, real_quotes, no_fx)
    assert val_ars.valuation_status == "OK"
    assert val_ars.total_market_value_ars == Decimal("165000.00")
    assert val_ars.total_market_value_usd is None
    assert val_ars.fx_ccl_used is None
    assert val_ars.holdings[0].weight_pct == Decimal("39.39")

    usd_only = Portfolio(
        id="pf-usd",
        name="Solo USD",
        cash_balance_ars=Decimal("0"),
        cash_balance_usd=Decimal("200.00"),
        holdings=[
            Holding(al30d, Decimal("1000"), Decimal("65.00"), Decimal("68.45"), Currency.USD)
        ],
    )
    val_usd = valuate_portfolio(usd_only, {}, no_fx)
    assert val_usd.valuation_status == "PARTIAL_STALE"
    assert val_usd.total_market_value_usd == Decimal("884.50")
    assert val_usd.total_market_value_ars is None
    assert val_usd.holdings[0].weight_pct == Decimal("77.39")


# ---------------------------------------------------------------------------
# Taxonomy, Ticker Classification, GD35 Currency, Scale Warnings & Import Scaling
# ---------------------------------------------------------------------------
def test_canonical_taxonomy_and_byma_classifier() -> None:
    assert normalize_asset_type("STOCK") == AssetType.EQUITY
    assert normalize_asset_type("ACCION") == AssetType.EQUITY
    assert normalize_asset_type("BOND") == AssetType.BOND_SOVEREIGN
    assert normalize_asset_type("ON") == AssetType.BOND_CORPORATE
    assert normalize_asset_type("LECAP") == AssetType.TREASURY_BILL
    assert normalize_asset_type("GIBBERISH") == AssetType.UNKNOWN
    assert Asset("X", "X", AssetType.UNKNOWN, Currency.ARS).is_equity is False
    assert Asset("X", "X", AssetType.UNKNOWN, Currency.ARS).is_fixed_income is False

    assert normalize_sector("FINANCIALS") == Sector.FINANCIAL_SERVICES
    assert normalize_sector("MATERIALS") == Sector.BASIC_MATERIALS
    assert normalize_sector("Real Estate & Agro") == Sector.REAL_ESTATE
    assert normalize_sector("Conglomerates") == Sector.INDUSTRIALS
    assert normalize_sector("Consumer Staples") == Sector.CONSUMER_DEFENSIVE
    assert normalize_sector("Automotive") == Sector.CONSUMER_CYCLICAL
    assert normalize_sector("Sovereign") == Sector.GOVERNMENT
    assert normalize_sector("Index ETF") == Sector.INDEX_ETF
    assert normalize_sector("Unrecognized") == Sector.OTHER

    # Previously misclassified tickers
    assert classify_byma_instrument("ALUA").asset_type == AssetType.EQUITY
    assert classify_byma_instrument("ALUA").price_unit == 1
    assert classify_byma_instrument("TXAR").asset_type == AssetType.EQUITY
    assert classify_byma_instrument("TXAR").price_unit == 1
    assert classify_byma_instrument("SUPV").asset_type == AssetType.EQUITY
    assert classify_byma_instrument("SUPV").price_unit == 1
    assert classify_byma_instrument("SHEL").asset_type == AssetType.UNKNOWN
    assert classify_byma_instrument("SHEL").price_unit == 1
    assert classify_byma_instrument("SBUX").asset_type == AssetType.UNKNOWN
    assert classify_byma_instrument("SBUX").price_unit == 1

    # Fixed income patterns
    assert classify_byma_instrument("AL30").asset_type == AssetType.BOND_SOVEREIGN
    assert classify_byma_instrument("AL30").price_unit == 100
    assert classify_byma_instrument("AL30").currency == Currency.ARS
    assert classify_byma_instrument("AL30D").asset_type == AssetType.BOND_SOVEREIGN
    assert classify_byma_instrument("AL30D").currency == Currency.USD
    assert classify_byma_instrument("AL30D").price_unit == 100
    assert classify_byma_instrument("GD35").currency == Currency.ARS
    assert classify_byma_instrument("GD35").price_unit == 100
    assert classify_byma_instrument("TX26").asset_type == AssetType.BOND_SOVEREIGN
    assert classify_byma_instrument("TX26").price_unit == 100
    assert classify_byma_instrument("S30J6").asset_type == AssetType.TREASURY_BILL
    assert classify_byma_instrument("S30J6").price_unit == 100
    assert classify_byma_instrument("YMCHO").asset_type == AssetType.BOND_CORPORATE
    assert classify_byma_instrument("YMCHO").price_unit == 100

    # GD35 is ARS, removed from USD_NATIVE_TICKERS
    assert "GD35" not in USD_NATIVE_TICKERS
    assert resolve_settlement_currency("GD35", "ARS") == "ARS"
    assert resolve_settlement_currency("GD35D", "ARS") == "USD"


def test_gross_amount_settlement_rebalance_and_scale_warning() -> None:
    assert gross_amount(Decimal("1000"), Decimal("83870.00"), 100) == Decimal("838700.00")

    res = settle_order(
        side="BUY",
        quantity=1000,
        price=Decimal("83870.00"),
        cash=Decimal("1000000.00"),
        held_quantity=Decimal("0"),
        held_average_price=Decimal("0"),
        price_unit=100,
    )
    assert res.gross == Decimal("838700.00")
    assert res.broker_fee == Decimal("4193.50")
    assert res.broker_vat == Decimal("880.64")
    assert res.market_fee == Decimal("838.70")
    assert res.net_amount == Decimal("844612.84")
    assert res.new_average_price == Decimal("83870.00000000")

    # Scale warning: AL30 in ARS < 2000 triggers warning; TX26 < 2000 does NOT unless unverified
    al30 = Asset(
        "AL30", "AL30", AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT, price_unit=100
    )
    tx26 = Asset(
        "TX26", "TX26", AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT, price_unit=100
    )
    pf = Portfolio(
        id="pf-warn",
        holdings=[
            Holding(al30, Decimal("1000"), Decimal("790.00"), Decimal("838.70"), Currency.ARS),
            Holding(
                tx26,
                Decimal("1000"),
                Decimal("1200.00"),
                Decimal("1250.00"),
                Currency.ARS,
                price_scale_unverified=False,
            ),
        ],
    )
    val = valuate_portfolio(pf, {}, FXSnapshot(ccl=Decimal("1750.00"), freshness="LIVE"))
    by_t = {h.ticker: h for h in val.holdings}
    assert by_t["AL30"].scale_warning is not None
    assert by_t["TX26"].scale_warning is None

    # Unverified flag triggers scale_warning on TX26
    pf_unv = Portfolio(
        id="pf-unv",
        holdings=[
            Holding(
                tx26,
                Decimal("1000"),
                Decimal("1200.00"),
                Decimal("1250.00"),
                Currency.ARS,
                price_scale_unverified=True,
            ),
        ],
    )
    val_unv = valuate_portfolio(pf_unv, {}, FXSnapshot(ccl=Decimal("1750.00"), freshness="LIVE"))
    assert val_unv.holdings[0].scale_warning is not None
    assert len(val_unv.warnings) >= 1

    # Rebalancer respects price_unit=100
    pf_reb = Portfolio(
        id="pf-reb",
        cash_balance_ars=Decimal("1000000.00"),
        holdings=[
            Holding(al30, Decimal("1000"), Decimal("80000.00"), Decimal("80000.00"), Currency.ARS)
        ],
    )
    plan = ToleranceBandRebalancer.generate_plan(
        pf_reb,
        [
            TargetAllocation(
                ticker="AL30", target_weight=Decimal("80.0"), tolerance_band=Decimal("5.0")
            )
        ],
        fx_ccl=Decimal("1750.00"),
    )
    # Total = 1,800,000; AL30 currently 800,000 (44.44%); target 80% -> delta ~ 640,000 -> 800 VN @ 800/VN
    assert len(plan.orders) == 1
    assert plan.orders[0].estimated_shares == 800
    assert plan.total_buy_amount == Decimal("640000.00")


def test_import_bond_scale_normalization_pairs_without_crossing() -> None:
    # Per 1 VN file (AL30D: qty 2500, price 68.45, ValorActual 171125.00) -> multiply by 100
    res_1vn = normalize_imported_bond_prices(
        ticker="AL30D",
        price_unit=100,
        quantity=Decimal("2500"),
        purchase_price=Decimal("60.00"),
        current_price=Decimal("68.45"),
        current_total=Decimal("171125.00"),
        initial_total=None,
    )
    assert res_1vn.current_price == Decimal("6845.00000000")
    assert res_1vn.purchase_price == Decimal("6000.00000000")
    assert res_1vn.scale_verified is True
    assert res_1vn.warning is not None

    # Already per 100 VN file -> keep price, no warning, verified
    res_100vn = normalize_imported_bond_prices(
        ticker="AL30D",
        price_unit=100,
        quantity=Decimal("2500"),
        purchase_price=Decimal("65.00"),
        current_price=Decimal("68.45"),
        current_total=Decimal("1711.25"),
        initial_total=Decimal("1625.00"),
    )
    assert res_100vn.current_price == Decimal("68.45")
    assert res_100vn.purchase_price == Decimal("65.00")
    assert res_100vn.scale_verified is True
    assert res_100vn.warning is None

    # Never cross purchase_price with current_total (gain > 2% would hide scale)
    res_no_cross = normalize_imported_bond_prices(
        ticker="AL30",
        price_unit=100,
        quantity=Decimal("1000"),
        purchase_price=Decimal("700.00"),
        current_price=None,
        current_total=Decimal("838700.00"),
        initial_total=None,
    )
    assert res_no_cross.purchase_price == Decimal("700.00")
    assert res_no_cross.scale_verified is False
    assert res_no_cross.warning is not None


# ---------------------------------------------------------------------------
# Criterion 5: Hypothesis Property-Based Tests
# ---------------------------------------------------------------------------
_money_st = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("10000000"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
_pos_price_st = st.decimals(
    min_value=Decimal("1.00"),
    max_value=Decimal("500000.00"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
_qty_st = st.integers(min_value=1, max_value=100000)
_fx_st = st.decimals(
    min_value=Decimal("1.00"),
    max_value=Decimal("10000.00"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)


@st.composite
def _holding_specs(draw: st.DrawFn) -> list[tuple[str, Currency, int, int, Decimal, Decimal]]:
    n = draw(st.integers(min_value=0, max_value=8))
    specs = []
    for i in range(n):
        currency = draw(st.sampled_from([Currency.ARS, Currency.USD]))
        price_unit = draw(st.sampled_from([1, 100]))
        qty = draw(_qty_st)
        buy_px = draw(_pos_price_st)
        cur_px = draw(_pos_price_st)
        specs.append((f"T{i}", currency, price_unit, qty, buy_px, cur_px))
    return specs


@settings(max_examples=80, deadline=None)
@given(
    cash_ars=_money_st,
    cash_usd=_money_st,
    specs=_holding_specs(),
    fx_ccl=_fx_st,
)
def test_hypothesis_valuation_fx_consistency_and_weight_sum(
    cash_ars: Decimal,
    cash_usd: Decimal,
    specs: list[tuple[str, Currency, int, int, Decimal, Decimal]],
    fx_ccl: Decimal,
) -> None:
    holdings = []
    for ticker, currency, price_unit, qty, buy_px, cur_px in specs:
        asset_type = AssetType.BOND_SOVEREIGN if price_unit == 100 else AssetType.EQUITY
        asset = Asset(
            ticker=ticker,
            name=ticker,
            asset_type=asset_type,
            currency=currency,
            sector=Sector.GOVERNMENT if price_unit == 100 else Sector.FINANCIAL_SERVICES,
            price_unit=price_unit,
        )
        holdings.append(
            Holding(
                asset=asset,
                quantity=Decimal(qty),
                average_buy_price=buy_px,
                current_price=cur_px,
                currency=currency,
            )
        )

    portfolio = Portfolio(
        id="hyp-pf",
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
        holdings=holdings,
    )
    val = valuate_portfolio(portfolio, {}, FXSnapshot(ccl=fx_ccl, freshness="LIVE"))

    assert val.total_market_value_ars is not None
    assert val.total_market_value_usd is not None
    assert abs(val.total_market_value_usd * fx_ccl - val.total_market_value_ars) <= (
        Decimal("0.01") * fx_ccl
    )

    if val.total_market_value_ars > Decimal("0"):
        cash_total_ars = cash_ars + (cash_usd * fx_ccl)
        holdings_raw_ars = sum(
            (
                gross_amount(h.quantity, h.current_price, h.asset.price_unit)
                * (fx_ccl if h.currency == Currency.USD else Decimal("1"))
                for h in holdings
            ),
            Decimal("0"),
        )
        total_raw_ars = cash_total_ars + holdings_raw_ars
        cash_weight_pct = ((cash_total_ars / total_raw_ars) * Decimal("100")).quantize(
            Decimal("0.01")
        )
        holdings_weight_sum = sum((h.weight_pct or Decimal("0")) for h in val.holdings)
        total_weight = holdings_weight_sum + cash_weight_pct
        tol = Decimal("0.01") * Decimal(len(holdings) + 1)
        assert abs(total_weight - Decimal("100.00")) <= tol


@settings(max_examples=80, deadline=None)
@given(
    qty=st.integers(min_value=1, max_value=50000),
    buy_px=st.decimals(min_value=Decimal("1.00"), max_value=Decimal("5000.00"), places=2),
    cur_px=st.decimals(min_value=Decimal("1.00"), max_value=Decimal("5000.00"), places=2),
    currency=st.sampled_from([Currency.ARS, Currency.USD]),
    fx_ccl=_fx_st,
)
def test_hypothesis_scaling_price_by_100_with_price_unit_100_is_invariant(
    qty: int,
    buy_px: Decimal,
    cur_px: Decimal,
    currency: Currency,
    fx_ccl: Decimal,
) -> None:
    a1 = Asset("B1", "B1", AssetType.EQUITY, currency, Sector.OTHER, price_unit=1)
    a100 = Asset("B1", "B1", AssetType.BOND_SOVEREIGN, currency, Sector.GOVERNMENT, price_unit=100)

    p1 = Portfolio(
        id="p1",
        holdings=[Holding(a1, Decimal(qty), buy_px, cur_px, currency)],
    )
    p100 = Portfolio(
        id="p100",
        holdings=[
            Holding(a100, Decimal(qty), buy_px * Decimal("100"), cur_px * Decimal("100"), currency)
        ],
    )

    fx = FXSnapshot(ccl=fx_ccl, freshness="LIVE")
    v1 = valuate_portfolio(p1, {}, fx)
    v100 = valuate_portfolio(p100, {}, fx)

    assert v1.total_market_value_ars == v100.total_market_value_ars
    assert v1.total_market_value_usd == v100.total_market_value_usd
    assert v1.total_cost_ars == v100.total_cost_ars
    assert v1.unrealized_pnl_ars == v100.unrealized_pnl_ars
    assert v1.holdings[0].market_value_native == v100.holdings[0].market_value_native

    cash = Decimal("500000000.00")
    s1 = settle_order("BUY", qty, cur_px, cash, Decimal("0"), Decimal("0"), price_unit=1)
    s100 = settle_order(
        "BUY", qty, cur_px * Decimal("100"), cash, Decimal("0"), Decimal("0"), price_unit=100
    )
    assert s1.gross == s100.gross
    assert s1.broker_fee == s100.broker_fee
    assert s1.broker_vat == s100.broker_vat
    assert s1.market_fee == s100.market_fee
    assert s1.net_amount == s100.net_amount
    assert s1.new_cash == s100.new_cash


def test_import_scale_with_contradictory_totals_is_not_converted() -> None:
    """One price matches 1 VN and the other 100 VN: neither scale is proven."""
    result = normalize_imported_bond_prices(
        ticker="AL30",
        price_unit=100,
        quantity=Decimal("1000"),
        purchase_price=Decimal("790"),
        initial_total=Decimal("790000"),
        current_price=Decimal("83870"),
        current_total=Decimal("838700"),
    )
    assert result.scale_verified is False
    assert result.converted_from_1vn is False
    assert result.current_price == Decimal("83870")
    assert result.warning is not None
