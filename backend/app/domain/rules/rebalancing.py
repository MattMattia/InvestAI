from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from app.domain.models.asset import classify_byma_instrument, gross_amount
from app.domain.models.fx import Currency
from app.domain.models.portfolio import InvestorProfile, Portfolio
from app.domain.services.order_settlement import compute_order_fees, resolve_settlement_currency
from app.domain.services.portfolio_valuation import RealQuote

_MONEY_SCALE = Decimal("0.01")
_EXACT_SCALE = Decimal("0.00000001")
_HUNDRED = Decimal("100")


def _to_dec(val: Decimal | float | int | str) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def _q2(val: Decimal) -> Decimal:
    q = val.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == Decimal("0") else q


class OrderSide(str, Enum):
    """Trading action suggested by the rebalancer."""

    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


@dataclass(frozen=True)
class TargetAllocation:
    """
    Desired target percentage weight and tolerance band for an individual asset.
    Weights are expressed in percentage terms (0.0 to 100.0).
    If tolerance_band is None, it defaults to the profile's tolerance band (3%, 5%, 8%).
    """

    ticker: str
    target_weight: Decimal  # Desired weight % (e.g. 25.0 = 25%)
    tolerance_band: Decimal | None = None

    def __post_init__(self) -> None:
        tw = _to_dec(self.target_weight)
        object.__setattr__(self, "target_weight", tw)
        tb = _to_dec(self.tolerance_band) if self.tolerance_band is not None else None
        object.__setattr__(self, "tolerance_band", tb)

        if tw < Decimal("0") or tw > _HUNDRED:
            raise ValueError(f"target_weight debe estar entre 0.0 y 100.0. Recibido: {tw}")
        if tb is not None and tb < Decimal("0"):
            raise ValueError(f"tolerance_band debe ser no negativa. Recibido: {tb}")


@dataclass(frozen=True)
class RebalanceOrder:
    """
    Actionable rebalancing order generated deterministically by the ToleranceBandRebalancer.
    """

    ticker: str
    side: OrderSide
    current_weight: Decimal  # Current portfolio weight %
    target_weight: Decimal  # Desired target weight %
    delta_weight: Decimal  # Difference: target_weight - current_weight
    delta_amount: Decimal  # Nominal cash amount to adjust in native settlement currency
    estimated_shares: int  # Truncated integer shares to trade
    price_used: Decimal  # Price per price_unit used for computation (0 if unavailable)
    justification: str  # Deterministic audit rationale
    currency: str = "ARS"
    price_unit: int = 1
    is_executable: bool = True
    price_freshness: str = "LIVE"


@dataclass(frozen=True)
class RebalancePlan:
    """
    Consolidated rebalance execution plan including liquidity validation.
    """

    orders: list[RebalanceOrder]
    total_buy_amount: Decimal
    total_sell_amount: Decimal
    net_cash_flow: Decimal  # total_sell_amount - total_buy_amount
    available_cash: Decimal
    is_liquidity_sufficient: bool
    liquidity_warning: str | None = None


class ToleranceBandRebalancer:
    """
    Deterministic Tolerance-band Rebalancing Engine in Decimal.
    Only triggers rebalance transactions when an asset's allocation breaches
    its target allocation by more than the tolerance threshold:
        |current_weight - target_weight| > tolerance_band
    """

    PROFILE_DEFAULT_BANDS: dict[InvestorProfile, Decimal] = {
        InvestorProfile.CONSERVATIVE: Decimal("3.0"),
        InvestorProfile.MODERATE: Decimal("5.0"),
        InvestorProfile.AGGRESSIVE: Decimal("8.0"),
    }

    PROFILE_DEFAULT_BANDS_DECIMAL: dict[InvestorProfile, Decimal] = {
        InvestorProfile.CONSERVATIVE: Decimal("0.03"),
        InvestorProfile.MODERATE: Decimal("0.05"),
        InvestorProfile.AGGRESSIVE: Decimal("0.08"),
    }

    @classmethod
    def get_default_band(cls, profile: InvestorProfile, as_decimal: bool = False) -> Decimal:
        if as_decimal:
            return cls.PROFILE_DEFAULT_BANDS_DECIMAL.get(profile, Decimal("0.05"))
        return cls.PROFILE_DEFAULT_BANDS.get(profile, Decimal("5.0"))

    @classmethod
    def calculate_orders(
        cls,
        portfolio: Portfolio,
        targets: list[TargetAllocation],
        prices: dict[str, Decimal | float] | None = None,
        fx_ccl: Decimal | float = Decimal("1"),
        include_hold: bool = False,
    ) -> list[RebalanceOrder]:
        plan = cls.generate_plan(
            portfolio=portfolio,
            targets=targets,
            prices=prices,
            fx_ccl=fx_ccl,
            include_hold=include_hold,
        )
        return plan.orders

    @classmethod
    def generate_plan(
        cls,
        portfolio: Portfolio,
        targets: list[TargetAllocation],
        prices: dict[str, Decimal | float] | None = None,
        fx_ccl: Decimal | float = Decimal("1"),
        include_hold: bool = False,
        real_quotes: Mapping[str, RealQuote] | None = None,
        scale_warning_tickers: Collection[str] | None = None,
        asset_metadata: Mapping[str, tuple[str, int]] | None = None,
        current_weights_override: Mapping[str, Decimal | None] | None = None,
    ) -> RebalancePlan:
        fx = _to_dec(fx_ccl)
        prices_map: dict[str, Decimal] = {
            k.strip().upper(): _to_dec(v) for k, v in (prices or {}).items()
        }
        scale_warn_set: frozenset[str] = frozenset(
            t.strip().upper() for t in (scale_warning_tickers or ())
        )
        meta_map: dict[str, tuple[str, int]] = {
            k.strip().upper(): v for k, v in (asset_metadata or {}).items()
        }

        total_port_val = portfolio.total_value_ars(fx_ccl=fx)
        base_weights = portfolio.get_holding_weights(fx_ccl=fx)
        if current_weights_override is not None:
            current_weights: dict[str, Decimal] = {
                k.strip().upper(): (v if v is not None else Decimal("0.00"))
                for k, v in current_weights_override.items()
            }
        else:
            current_weights = base_weights

        profile = getattr(portfolio, "investor_profile", InvestorProfile.MODERATE)
        if isinstance(profile, str):
            try:
                profile = InvestorProfile(profile)
            except ValueError:
                profile = InvestorProfile.MODERATE

        default_band = cls.PROFILE_DEFAULT_BANDS.get(profile, Decimal("5.0"))
        holdings_by_ticker = {h.asset.ticker.strip().upper(): h for h in portfolio.holdings}

        orders: list[RebalanceOrder] = []
        total_buy_val = Decimal("0")
        total_sell_val = Decimal("0")
        net_sells_ars = Decimal("0")
        net_buys_ars = Decimal("0")
        net_sells_usd = Decimal("0")
        net_buys_usd = Decimal("0")

        for target in targets:
            ticker = target.ticker.strip().upper()
            w_target = target.target_weight
            band = target.tolerance_band if target.tolerance_band is not None else default_band
            if Decimal("0") < band <= Decimal("0.20"):
                band = band * _HUNDRED

            w_current = current_weights.get(ticker, Decimal("0.00"))
            delta_w = _q2(w_target - w_current)
            abs_drift = abs(w_current - w_target)

            holding = holdings_by_ticker.get(ticker)
            if holding is not None:
                price_unit = holding.asset.price_unit
                asset_curr = (
                    holding.currency.value
                    if isinstance(holding.currency, Currency)
                    else str(holding.currency)
                )
            elif ticker in meta_map:
                asset_curr, price_unit = meta_map[ticker]
            else:
                classified = classify_byma_instrument(ticker)
                price_unit = classified.price_unit
                asset_curr = classified.currency.value

            settlement_curr = resolve_settlement_currency(ticker, asset_curr)
            is_usd = settlement_curr == "USD"

            rq = real_quotes.get(ticker) if real_quotes is not None else None
            if rq is not None and rq.currency not in (None, settlement_curr):
                rq = None
            used_custom_price = ticker in prices_map
            if used_custom_price:
                raw_price: Decimal | None = prices_map[ticker]
                price_freshness = rq.freshness if rq is not None else "STALE"
            elif real_quotes is not None:
                if (
                    rq is not None
                    and rq.freshness in ("LIVE", "DELAYED")
                    and rq.price > Decimal("0")
                ):
                    raw_price = rq.price
                    price_freshness = rq.freshness
                else:
                    raw_price = None
                    price_freshness = "STALE"
            else:
                raw_price = holding.current_price if holding is not None else None
                price_freshness = (
                    "LIVE" if (raw_price is not None and raw_price > Decimal("0")) else "STALE"
                )

            if raw_price is None or raw_price <= Decimal("0"):
                price = Decimal("0")
            else:
                price = raw_price.quantize(_EXACT_SCALE, rounding=ROUND_HALF_UP)

            if abs_drift > band:
                delta_ars = ((w_target - w_current) / _HUNDRED) * total_port_val
                delta_native = (
                    abs(delta_ars) / fx if (is_usd and fx > Decimal("0")) else abs(delta_ars)
                )
                price_per_vn = price / Decimal(price_unit) if price > Decimal("0") else Decimal("0")
                shares = int(delta_native / price_per_vn) if price_per_vn > Decimal("0") else 0
                if w_current > w_target and holding is not None:
                    # Weights are rounded to 0.01 %: never sell more than the position holds
                    shares = min(shares, int(holding.quantity))
                actual_trade_native = (
                    _q2(gross_amount(shares, price, price_unit))
                    if (shares > 0 and price > Decimal("0"))
                    else Decimal("0.00")
                )
                actual_trade_val = actual_trade_native * fx if is_usd else actual_trade_native

                has_valid_real = (
                    rq is not None
                    and rq.freshness in ("LIVE", "DELAYED")
                    and rq.price > Decimal("0")
                    if real_quotes is not None
                    else price > Decimal("0")
                )
                is_executable = (
                    (not used_custom_price)
                    and has_valid_real
                    and (ticker not in scale_warn_set)
                    and (shares >= 1)
                )

                if w_current > w_target:
                    side = OrderSide.SELL
                    line_delta_amount = -actual_trade_native
                    total_sell_val += actual_trade_val
                    if actual_trade_native > Decimal("0"):
                        _, _, _, fees = compute_order_fees(actual_trade_native)
                        net_proceeds = actual_trade_native - fees
                        if is_usd:
                            net_sells_usd += net_proceeds
                        else:
                            net_sells_ars += net_proceeds
                    justification = (
                        f"Activo '{ticker}' sobreponderado ({w_current:.2f}% vs objetivo {w_target:.2f}%). "
                        f"Desvío de {abs_drift:.2f}% supera la banda de tolerancia (±{band:.2f}%). "
                        f"Vender {shares} nominales estimados."
                    )
                else:
                    side = OrderSide.BUY
                    line_delta_amount = actual_trade_native
                    total_buy_val += actual_trade_val
                    if actual_trade_native > Decimal("0"):
                        _, _, _, fees = compute_order_fees(actual_trade_native)
                        total_cost = actual_trade_native + fees
                        if is_usd:
                            net_buys_usd += total_cost
                        else:
                            net_buys_ars += total_cost
                    justification = (
                        f"Activo '{ticker}' subponderado ({w_current:.2f}% vs objetivo {w_target:.2f}%). "
                        f"Desvío de {abs_drift:.2f}% supera la banda de tolerancia (±{band:.2f}%). "
                        f"Comprar {shares} nominales estimados."
                    )

                orders.append(
                    RebalanceOrder(
                        ticker=ticker,
                        side=side,
                        current_weight=w_current,
                        target_weight=w_target,
                        delta_weight=delta_w,
                        delta_amount=line_delta_amount,
                        estimated_shares=shares,
                        price_used=price,
                        justification=justification,
                        currency=settlement_curr,
                        price_unit=price_unit,
                        is_executable=is_executable,
                        price_freshness=price_freshness,
                    )
                )
            elif include_hold:
                orders.append(
                    RebalanceOrder(
                        ticker=ticker,
                        side=OrderSide.HOLD,
                        current_weight=w_current,
                        target_weight=w_target,
                        delta_weight=delta_w,
                        delta_amount=Decimal("0.00"),
                        estimated_shares=0,
                        price_used=price,
                        justification=(
                            f"Activo '{ticker}' dentro de la banda de tolerancia "
                            f"(Desvío {abs_drift:.2f}% <= ±{band:.2f}%). Mantener posición sin operar."
                        ),
                        currency=settlement_curr,
                        price_unit=price_unit,
                        is_executable=False,
                        price_freshness=price_freshness,
                    )
                )

        available_cash = portfolio.cash_balance_ars + (portfolio.cash_balance_usd * fx)
        ars_liquidity = portfolio.cash_balance_ars + net_sells_ars
        usd_liquidity = portfolio.cash_balance_usd + net_sells_usd
        ars_sufficient = net_buys_ars <= (ars_liquidity + Decimal("0.0001"))
        usd_sufficient = net_buys_usd <= (usd_liquidity + Decimal("0.0001"))
        is_sufficient = ars_sufficient and usd_sufficient

        warning_msg: str | None = None
        if not is_sufficient:
            deficit_parts: list[str] = []
            if not ars_sufficient:
                deficit_ars = _q2(net_buys_ars - ars_liquidity)
                deficit_parts.append(f"ARS ${deficit_ars:,.2f}")
            if not usd_sufficient:
                deficit_usd = _q2(net_buys_usd - usd_liquidity)
                deficit_parts.append(f"USD ${deficit_usd:,.2f}")
            warning_msg = (
                "Alerta de Liquidez: Las compras sugeridas con aranceles superan el efectivo "
                "disponible sumado a las ventas netas estimadas. "
                f"Déficit por moneda de liquidación: {', '.join(deficit_parts)}."
            )

        return RebalancePlan(
            orders=orders,
            total_buy_amount=_q2(total_buy_val),
            total_sell_amount=_q2(total_sell_val),
            net_cash_flow=_q2(total_sell_val - total_buy_val),
            available_cash=_q2(available_cash),
            is_liquidity_sufficient=is_sufficient,
            liquidity_warning=warning_msg,
        )
