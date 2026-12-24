"""
Pure domain unified portfolio valuation and broker import bond-scale normalization (L-08b T-08b.3).

Framework-free Layer 1 service: zero imports of FastAPI, SQLAlchemy, HTTP, or infrastructure.
All monetary calculations use exact Decimal arithmetic with intermediate precision 38,
rounding monetary outputs HALF_UP to 0.01 and percentage weights HALF_UP to 0.01%.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Literal

from app.domain.models.asset import (
    ARS_USD_SOVEREIGNS,
    gross_amount,
)
from app.domain.models.fx import Currency
from app.domain.models.portfolio import Holding, Portfolio
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.order_settlement import resolve_settlement_currency

__all__ = [
    "BondScaleNormalizationResult",
    "FXSnapshot",
    "HoldingValuation",
    "IMPORT_SCALE_TOLERANCE",
    "PortfolioValuation",
    "RealQuote",
    "SCALE_WARNING_MESSAGE",
    "SOVEREIGN_ARS_SCALE_WARNING_THRESHOLD",
    "detect_holding_scale_warning",
    "gross_amount",
    "normalize_imported_bond_prices",
    "valuate_portfolio",
]

_INTERMEDIATE_PRECISION: int = 38
_MONEY_SCALE: Decimal = Decimal("0.01")
_PRICE_SCALE: Decimal = Decimal("0.00000001")
_HUNDRED: Decimal = Decimal("100")
_ZERO: Decimal = Decimal("0")
_MAX_PRICE_CEILING: Decimal = Decimal("1000000000000")

# Threshold valid for hard-dollar sovereign bonds in ARS at current price/CCL levels.
# Applied exclusively to ARS_USD_SOVEREIGNS denominated in ARS.
SOVEREIGN_ARS_SCALE_WARNING_THRESHOLD: Decimal = Decimal("2000")
IMPORT_SCALE_TOLERANCE: Decimal = Decimal("0.02")
SCALE_WARNING_MESSAGE: str = "Revisar escala de precio: este bono cotiza cada 100 VN en BYMA."

FreshnessLiteral = Literal["LIVE", "DELAYED", "STALE"]
ValuationStatusLiteral = Literal["OK", "PARTIAL_STALE", "FX_UNAVAILABLE"]


def _q2(val: Decimal) -> Decimal:
    q = val.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == _ZERO else q


@dataclass(frozen=True)
class RealQuote:
    """Real observed market quote and its freshness for a single ticker."""

    price: Decimal
    freshness: FreshnessLiteral = "STALE"
    # Currency the source quotes in; None means the native currency of the holding
    currency: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.price, Decimal):
            object.__setattr__(self, "price", coerce_finite_decimal(self.price, "price"))
        fresh = str(self.freshness).strip().upper()
        if fresh not in {"LIVE", "DELAYED", "STALE"}:
            fresh = "STALE"
        object.__setattr__(self, "freshness", fresh)


@dataclass(frozen=True)
class FXSnapshot:
    """Observed real CCL FX snapshot. ``ccl`` is None when no real FX has been observed."""

    ccl: Decimal | None = None
    freshness: FreshnessLiteral = "STALE"

    def __post_init__(self) -> None:
        if self.ccl is not None:
            dec = (
                self.ccl
                if isinstance(self.ccl, Decimal)
                else coerce_finite_decimal(self.ccl, "fx_ccl")
            )
            if dec <= _ZERO:
                raise ValueError("FXSnapshot.ccl must be strictly positive when provided.")
            object.__setattr__(self, "ccl", dec)
        fresh = str(self.freshness).strip().upper()
        if fresh not in {"LIVE", "DELAYED", "STALE"}:
            fresh = "STALE"
        object.__setattr__(self, "freshness", fresh)


@dataclass(frozen=True)
class HoldingValuation:
    """Exact Decimal valuation breakdown for a single portfolio holding."""

    ticker: str
    currency: Literal["ARS", "USD"]
    price_unit: int
    quantity: Decimal
    average_buy_price: Decimal
    current_price: Decimal
    price_freshness: FreshnessLiteral
    price_is_real: bool
    total_cost_native: Decimal
    market_value_native: Decimal
    unrealized_pnl_native: Decimal
    total_cost_ars: Decimal | None
    market_value_ars: Decimal | None
    unrealized_pnl_ars: Decimal | None
    unrealized_pnl_pct: Decimal
    market_value_usd: Decimal | None
    weight_pct: Decimal | None
    scale_warning: str | None


@dataclass(frozen=True)
class PortfolioValuation:
    """Single-source-of-truth valuation output for every portfolio endpoint and risk rule."""

    total_market_value_ars: Decimal | None
    total_market_value_usd: Decimal | None
    total_cost_ars: Decimal | None
    unrealized_pnl_ars: Decimal | None
    unrealized_pnl_pct: Decimal | None
    subtotal_ars: Decimal
    subtotal_usd: Decimal
    fx_ccl_used: Decimal | None
    fx_data_freshness: FreshnessLiteral
    fx_used_for_consolidation: bool
    stale_tickers: list[str]
    warnings: list[str]
    valuation_status: ValuationStatusLiteral
    holdings: list[HoldingValuation]
    valued_portfolio: Portfolio


@dataclass(frozen=True)
class BondScaleNormalizationResult:
    """Outcome of checking and normalizing an imported fixed-income row against its row totals."""

    purchase_price: Decimal | None
    current_price: Decimal | None
    scale_verified: bool
    converted_from_1vn: bool
    warning: str | None


def _extract_quote(raw_entry: RealQuote | Mapping[str, Any] | None) -> RealQuote | None:
    if raw_entry is None:
        return None
    if isinstance(raw_entry, RealQuote):
        return raw_entry
    if isinstance(raw_entry, Mapping):
        raw_price = raw_entry.get("price")
        if raw_price is None:
            return None
        price_dec = coerce_finite_decimal(raw_price, "price")
        if price_dec <= _ZERO:
            return None
        fresh = str(
            raw_entry.get("freshness") or raw_entry.get("data_freshness") or "STALE"
        ).upper()
        if fresh not in {"LIVE", "DELAYED", "STALE"}:
            fresh = "STALE"
        return RealQuote(price=price_dec, freshness=fresh)  # type: ignore[arg-type]
    return None


def detect_holding_scale_warning(
    ticker: str,
    currency: str,
    average_buy_price: Decimal,
    effective_price: Decimal,
    price_scale_unverified: bool,
) -> str | None:
    if price_scale_unverified:
        return SCALE_WARNING_MESSAGE
    if ticker in ARS_USD_SOVEREIGNS and currency == "ARS":
        if (_ZERO < effective_price < SOVEREIGN_ARS_SCALE_WARNING_THRESHOLD) or (
            _ZERO < average_buy_price < SOVEREIGN_ARS_SCALE_WARNING_THRESHOLD
        ):
            return SCALE_WARNING_MESSAGE
    return None


_detect_holding_scale_warning = detect_holding_scale_warning


def valuate_portfolio(
    portfolio: Portfolio,
    real_quotes: Mapping[str, RealQuote | Mapping[str, Any]] | None,
    fx_snapshot: FXSnapshot | None,
) -> PortfolioValuation:
    """
    Valuate a portfolio deterministically in Decimal with a single quote-unit division.

    Rules:
    - Never uses hardcoded 1300 or uninitialized FX seeds.
    - When fx_ccl is unavailable (None):
      - Pure ARS portfolio: exact ARS totals and weights; total_market_value_usd = None.
      - Pure USD portfolio: exact USD totals and weights; total_market_value_ars = None.
      - Mixed ARS + USD portfolio: valuation_status = "FX_UNAVAILABLE", separate subtotals only,
        consolidated totals and weights are None.
    - FX_UNAVAILABLE takes precedence over PARTIAL_STALE.
    """
    quotes_map = real_quotes or {}
    fx = fx_snapshot if fx_snapshot is not None else FXSnapshot(ccl=None, freshness="STALE")
    fx_ccl = fx.ccl
    fx_freshness: FreshnessLiteral = fx.freshness if fx_ccl is not None else "STALE"

    cash_ars = coerce_finite_decimal(portfolio.cash_balance_ars, "cash_balance_ars")
    cash_usd = coerce_finite_decimal(portfolio.cash_balance_usd, "cash_balance_usd")

    has_ars_holding = False
    has_usd_holding = False

    # Intermediate per-holding raw data before weights are computed
    intermediate: list[dict[str, Any]] = []
    valued_domain_holdings: list[Holding] = []
    stale_tickers: list[str] = []
    warnings: list[str] = []

    holdings_ars_raw = _ZERO
    holdings_usd_raw = _ZERO
    cost_ars_raw = _ZERO
    cost_usd_raw = _ZERO

    with localcontext() as ctx:
        ctx.prec = _INTERMEDIATE_PRECISION

        for h in portfolio.holdings:
            ticker = (h.asset.ticker or "").strip().upper()
            price_unit = h.asset.price_unit
            asset_curr_str = (
                h.asset.currency.value
                if isinstance(h.asset.currency, Currency)
                else str(h.asset.currency)
            )
            native_curr: Literal["ARS", "USD"] = (
                "USD" if resolve_settlement_currency(ticker, asset_curr_str) == "USD" else "ARS"
            )
            if native_curr == "USD":
                has_usd_holding = True
            else:
                has_ars_holding = True

            quote = _extract_quote(quotes_map.get(ticker))
            if quote is not None and quote.currency not in (None, native_curr):
                quote = None
            if quote is not None:
                effective_price = quote.price
                price_freshness: FreshnessLiteral = quote.freshness
                price_is_real = True
            else:
                effective_price = h.current_price
                price_freshness = "STALE"
                price_is_real = False

            if price_freshness == "STALE" and ticker not in stale_tickers:
                stale_tickers.append(ticker)

            scale_warning = _detect_holding_scale_warning(
                ticker=ticker,
                currency=native_curr,
                average_buy_price=h.average_buy_price,
                effective_price=effective_price,
                price_scale_unverified=bool(getattr(h, "price_scale_unverified", False)),
            )
            if scale_warning is not None:
                warnings.append(f"{ticker}: {scale_warning}")

            val_native_raw = gross_amount(h.quantity, effective_price, price_unit)
            cost_native_raw = gross_amount(h.quantity, h.average_buy_price, price_unit)
            pnl_native_raw = val_native_raw - cost_native_raw
            pnl_pct = (
                _q2((pnl_native_raw / cost_native_raw) * _HUNDRED)
                if cost_native_raw > _ZERO
                else Decimal("0.00")
            )

            if native_curr == "ARS":
                holdings_ars_raw += val_native_raw
                cost_ars_raw += cost_native_raw
                val_ars_raw: Decimal | None = val_native_raw
                cost_h_ars_raw: Decimal | None = cost_native_raw
                val_usd_raw: Decimal | None = (
                    val_native_raw / fx_ccl if fx_ccl is not None else None
                )
            else:
                holdings_usd_raw += val_native_raw
                cost_usd_raw += cost_native_raw
                val_usd_raw = val_native_raw
                val_ars_raw = val_native_raw * fx_ccl if fx_ccl is not None else None
                cost_h_ars_raw = cost_native_raw * fx_ccl if fx_ccl is not None else None

            pnl_ars_raw = (
                (val_ars_raw - cost_h_ars_raw)
                if (val_ars_raw is not None and cost_h_ars_raw is not None)
                else None
            )

            valued_domain_holdings.append(
                Holding(
                    asset=replace(h.asset, currency=Currency(native_curr)),
                    quantity=h.quantity,
                    average_buy_price=h.average_buy_price,
                    current_price=effective_price,
                    currency=Currency(native_curr),
                    target_weight_pct=h.target_weight_pct,
                    price_scale_unverified=bool(getattr(h, "price_scale_unverified", False)),
                )
            )

            intermediate.append(
                {
                    "ticker": ticker,
                    "currency": native_curr,
                    "price_unit": price_unit,
                    "quantity": h.quantity,
                    "average_buy_price": h.average_buy_price,
                    "current_price": effective_price,
                    "price_freshness": price_freshness,
                    "price_is_real": price_is_real,
                    "total_cost_native": _q2(cost_native_raw),
                    "market_value_native": _q2(val_native_raw),
                    "unrealized_pnl_native": _q2(pnl_native_raw),
                    "total_cost_ars": _q2(cost_h_ars_raw) if cost_h_ars_raw is not None else None,
                    "market_value_ars": _q2(val_ars_raw) if val_ars_raw is not None else None,
                    "unrealized_pnl_ars": _q2(pnl_ars_raw) if pnl_ars_raw is not None else None,
                    "unrealized_pnl_pct": pnl_pct,
                    "market_value_usd": _q2(val_usd_raw) if val_usd_raw is not None else None,
                    "scale_warning": scale_warning,
                    "_val_ars_raw": val_ars_raw,
                    "_val_usd_raw": val_usd_raw,
                }
            )

        has_ars = (cash_ars != _ZERO) or has_ars_holding
        has_usd = (cash_usd != _ZERO) or has_usd_holding
        is_mixed = has_ars and has_usd

        subtotal_ars_raw = holdings_ars_raw + cash_ars
        subtotal_usd_raw = holdings_usd_raw + cash_usd
        subtotal_ars = _q2(subtotal_ars_raw)
        subtotal_usd = _q2(subtotal_usd_raw)

        fx_used_for_consolidation = is_mixed and fx_ccl is not None

        if is_mixed and fx_ccl is None:
            # Mixed portfolio without real FX: never mix currencies
            total_mkt_ars: Decimal | None = None
            total_mkt_usd: Decimal | None = None
            total_cost_ars_out: Decimal | None = None
            total_pnl_ars_out: Decimal | None = None
            total_pnl_pct_out: Decimal | None = None
            valuation_status: ValuationStatusLiteral = "FX_UNAVAILABLE"
            weight_mode = "NONE"
            denom_raw = _ZERO
        elif fx_ccl is not None:
            # Real FX available: consolidate in both ARS and USD
            total_ars_raw = subtotal_ars_raw + (subtotal_usd_raw * fx_ccl)
            total_usd_raw = total_ars_raw / fx_ccl
            total_holdings_ars_raw = holdings_ars_raw + (holdings_usd_raw * fx_ccl)
            total_cost_ars_raw = cost_ars_raw + (cost_usd_raw * fx_ccl)
            total_pnl_ars_raw = total_holdings_ars_raw - total_cost_ars_raw

            total_mkt_ars = _q2(total_ars_raw)
            total_mkt_usd = _q2(total_usd_raw)
            total_cost_ars_out = _q2(total_cost_ars_raw)
            total_pnl_ars_out = _q2(total_pnl_ars_raw)
            total_pnl_pct_out = (
                _q2((total_pnl_ars_raw / total_cost_ars_raw) * _HUNDRED)
                if total_cost_ars_raw > _ZERO
                else Decimal("0.00")
            )
            valuation_status = (
                "PARTIAL_STALE"
                if (stale_tickers or (is_mixed and fx_freshness == "STALE"))
                else "OK"
            )
            weight_mode = "ARS"
            denom_raw = total_ars_raw
        elif has_usd and not has_ars:
            # Pure USD portfolio without FX: exact in USD, ARS totals are None
            total_usd_raw = subtotal_usd_raw
            total_pnl_usd_raw = holdings_usd_raw - cost_usd_raw
            total_mkt_ars = None
            total_mkt_usd = _q2(total_usd_raw)
            total_cost_ars_out = None
            total_pnl_ars_out = None
            total_pnl_pct_out = (
                _q2((total_pnl_usd_raw / cost_usd_raw) * _HUNDRED)
                if cost_usd_raw > _ZERO
                else Decimal("0.00")
            )
            valuation_status = "PARTIAL_STALE" if stale_tickers else "OK"
            weight_mode = "USD"
            denom_raw = total_usd_raw
        else:
            # Pure ARS (or empty) portfolio without FX: exact in ARS, USD total is None
            total_ars_raw = subtotal_ars_raw
            total_pnl_ars_raw = holdings_ars_raw - cost_ars_raw
            total_mkt_ars = _q2(total_ars_raw)
            total_mkt_usd = None
            total_cost_ars_out = _q2(cost_ars_raw)
            total_pnl_ars_out = _q2(total_pnl_ars_raw)
            total_pnl_pct_out = (
                _q2((total_pnl_ars_raw / cost_ars_raw) * _HUNDRED)
                if cost_ars_raw > _ZERO
                else Decimal("0.00")
            )
            valuation_status = "PARTIAL_STALE" if stale_tickers else "OK"
            weight_mode = "ARS"
            denom_raw = total_ars_raw

        holding_valuations: list[HoldingValuation] = []
        for item in intermediate:
            if weight_mode == "NONE":
                weight_pct: Decimal | None = None
            elif denom_raw <= _ZERO:
                weight_pct = Decimal("0.00")
            elif weight_mode == "ARS":
                num_raw = item["_val_ars_raw"]
                weight_pct = _q2((num_raw / denom_raw) * _HUNDRED) if num_raw is not None else None
            else:
                num_raw = item["_val_usd_raw"]
                weight_pct = _q2((num_raw / denom_raw) * _HUNDRED) if num_raw is not None else None

            holding_valuations.append(
                HoldingValuation(
                    ticker=item["ticker"],
                    currency=item["currency"],
                    price_unit=item["price_unit"],
                    quantity=item["quantity"],
                    average_buy_price=item["average_buy_price"],
                    current_price=item["current_price"],
                    price_freshness=item["price_freshness"],
                    price_is_real=item["price_is_real"],
                    total_cost_native=item["total_cost_native"],
                    market_value_native=item["market_value_native"],
                    unrealized_pnl_native=item["unrealized_pnl_native"],
                    total_cost_ars=item["total_cost_ars"],
                    market_value_ars=item["market_value_ars"],
                    unrealized_pnl_ars=item["unrealized_pnl_ars"],
                    unrealized_pnl_pct=item["unrealized_pnl_pct"],
                    market_value_usd=item["market_value_usd"],
                    weight_pct=weight_pct,
                    scale_warning=item["scale_warning"],
                )
            )

    valued_portfolio = Portfolio(
        id=portfolio.id,
        name=portfolio.name,
        investor_profile=portfolio.investor_profile,
        holdings=valued_domain_holdings,
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
    )

    return PortfolioValuation(
        total_market_value_ars=total_mkt_ars,
        total_market_value_usd=total_mkt_usd,
        total_cost_ars=total_cost_ars_out,
        unrealized_pnl_ars=total_pnl_ars_out,
        unrealized_pnl_pct=total_pnl_pct_out,
        subtotal_ars=subtotal_ars,
        subtotal_usd=subtotal_usd,
        fx_ccl_used=fx_ccl,
        fx_data_freshness=fx_freshness,
        fx_used_for_consolidation=fx_used_for_consolidation,
        stale_tickers=stale_tickers,
        warnings=warnings,
        valuation_status=valuation_status,
        holdings=holding_valuations,
        valued_portfolio=valued_portfolio,
    )


def _scale_matches_1vn(quantity: Decimal, price: Decimal, total: Decimal) -> bool:
    return abs(quantity * price - total) <= IMPORT_SCALE_TOLERANCE * total


def _scale_matches_100vn(quantity: Decimal, price: Decimal, total: Decimal) -> bool:
    return abs((quantity / _HUNDRED) * price - total) <= IMPORT_SCALE_TOLERANCE * total


def _multiply_price_100(price: Decimal | None) -> Decimal | None:
    if price is None or price <= _ZERO:
        return price
    scaled = (price * _HUNDRED).quantize(_PRICE_SCALE, rounding=ROUND_HALF_UP)
    if scaled >= _MAX_PRICE_CEILING:
        raise ValueError(f"Scaled bond price {scaled} exceeds numeric ceiling (< 10^12).")
    return scaled


def normalize_imported_bond_prices(
    *,
    ticker: str,
    price_unit: int,
    quantity: Decimal,
    purchase_price: Decimal | None = None,
    current_price: Decimal | None = None,
    current_total: Decimal | None = None,
    initial_total: Decimal | None = None,
) -> BondScaleNormalizationResult:
    """
    Pure broker-import scale checker for fixed-income instruments (price_unit == 100).

    Compares each price strictly against its own total:
    - current_price <-> current_total (Valor Actual / Importe)
    - purchase_price <-> initial_total (Valor Inicial)
    Never crosses them because accumulated gain/loss exceeds 2% and would mask scale.
    """
    if price_unit != 100 or quantity <= _ZERO:
        return BondScaleNormalizationResult(
            purchase_price=purchase_price,
            current_price=current_price,
            scale_verified=True,
            converted_from_1vn=False,
            warning=None,
        )

    pairs: list[tuple[Decimal, Decimal]] = []
    if (
        current_price is not None
        and current_price > _ZERO
        and current_total is not None
        and current_total > _ZERO
    ):
        pairs.append((current_price, current_total))
    if (
        purchase_price is not None
        and purchase_price > _ZERO
        and initial_total is not None
        and initial_total > _ZERO
    ):
        pairs.append((purchase_price, initial_total))

    with localcontext() as ctx:
        ctx.prec = _INTERMEDIATE_PRECISION
        matched_1vn = any(_scale_matches_1vn(quantity, px, tot) for px, tot in pairs)
        matched_100vn = any(_scale_matches_100vn(quantity, px, tot) for px, tot in pairs)

        # Contradictory evidence proves neither scale: keep the prices and leave them unverified
        if matched_1vn and not matched_100vn:
            return BondScaleNormalizationResult(
                purchase_price=_multiply_price_100(purchase_price),
                current_price=_multiply_price_100(current_price),
                scale_verified=True,
                converted_from_1vn=True,
                warning=(
                    f"{ticker}: precio detectado por 1 VN según importe de fila; "
                    "se convirtió a escala c/100 VN conservando la cantidad nominal."
                ),
            )
        if matched_100vn and not matched_1vn:
            return BondScaleNormalizationResult(
                purchase_price=purchase_price,
                current_price=current_price,
                scale_verified=True,
                converted_from_1vn=False,
                warning=None,
            )

    return BondScaleNormalizationResult(
        purchase_price=purchase_price,
        current_price=current_price,
        scale_verified=False,
        converted_from_1vn=False,
        warning=(
            f"{ticker}: no se pudo verificar la escala c/100 VN con el importe del archivo; "
            "se conservó el precio importado sin convertir."
        ),
    )
