from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from app.domain.models.portfolio import InvestorProfile, Portfolio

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
    delta_amount: Decimal  # Nominal cash amount to adjust in base currency
    estimated_shares: int  # Truncated integer shares to trade
    price_used: Decimal  # Price per share used for computation (0 if unavailable)
    justification: str  # Deterministic audit rationale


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
    ) -> RebalancePlan:
        fx = _to_dec(fx_ccl)
        prices_map: dict[str, Decimal] = {k: _to_dec(v) for k, v in (prices or {}).items()}
        total_port_val = portfolio.total_value_ars(fx_ccl=fx)
        current_weights = portfolio.get_holding_weights(fx_ccl=fx)

        profile = getattr(portfolio, "investor_profile", InvestorProfile.MODERATE)
        if isinstance(profile, str):
            try:
                profile = InvestorProfile(profile)
            except ValueError:
                profile = InvestorProfile.MODERATE

        default_band = cls.PROFILE_DEFAULT_BANDS.get(profile, Decimal("5.0"))
        holdings_by_ticker = {h.asset.ticker: h for h in portfolio.holdings}

        orders: list[RebalanceOrder] = []
        total_buy_val = Decimal("0")
        total_sell_val = Decimal("0")

        for target in targets:
            ticker = target.ticker
            w_target = target.target_weight
            band = target.tolerance_band if target.tolerance_band is not None else default_band
            if Decimal("0") < band <= Decimal("0.20"):
                band = band * _HUNDRED

            w_current = current_weights.get(ticker, Decimal("0.00"))
            delta_w = _q2(w_target - w_current)
            abs_drift = abs(w_current - w_target)

            holding = holdings_by_ticker.get(ticker)
            raw_price = prices_map.get(ticker)
            if raw_price is None and holding is not None:
                raw_price = holding.current_price
            if raw_price is None or raw_price <= Decimal("0"):
                price = Decimal("0")
            else:
                price = raw_price.quantize(_EXACT_SCALE, rounding=ROUND_HALF_UP)

            if abs_drift > band:
                delta_amt = _q2(((w_target - w_current) / _HUNDRED) * total_port_val)
                shares = int(abs(delta_amt) / price) if price > Decimal("0") else 0
                actual_trade_val = Decimal(shares) * price

                if w_current > w_target:
                    side = OrderSide.SELL
                    total_sell_val += actual_trade_val
                    justification = (
                        f"Activo '{ticker}' sobreponderado ({w_current:.2f}% vs objetivo {w_target:.2f}%). "
                        f"Desvío de {abs_drift:.2f}% supera la banda de tolerancia (±{band:.2f}%). "
                        f"Vender {shares} nominales estimados."
                    )
                else:
                    side = OrderSide.BUY
                    total_buy_val += actual_trade_val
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
                        delta_amount=delta_amt,
                        estimated_shares=shares,
                        price_used=price,
                        justification=justification,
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
                    )
                )

        available_cash = portfolio.cash_balance_ars + (portfolio.cash_balance_usd * fx)
        total_liquidity_available = available_cash + total_sell_val
        is_sufficient = total_buy_val <= (total_liquidity_available + Decimal("0.0001"))

        warning_msg: str | None = None
        if not is_sufficient:
            deficit = _q2(total_buy_val - total_liquidity_available)
            warning_msg = (
                f"Alerta de Liquidez: Las compras sugeridas superan el efectivo disponible "
                f"sumado a las ventas estimadas. "
                f"Déficit de capital para ejecutar rebalanceo: ${deficit:,.2f}."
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
