from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from app.domain.models.asset import Asset, AssetType, Currency, Sector, gross_amount

_MONEY_SCALE = Decimal("0.01")
_HUNDRED = Decimal("100")


def _to_decimal(val: Decimal | float | int | str) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _q2(val: Decimal) -> Decimal:
    q = val.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == Decimal("0") else q


class InvestorProfile(str, Enum):
    """Risk tolerance profile capturing investor preferences (F1.2)."""

    CONSERVATIVE = "CONSERVATIVE"
    MODERATE = "MODERATE"
    AGGRESSIVE = "AGGRESSIVE"


@dataclass
class Holding:
    """
    Representation of an individual asset position inside a portfolio.
    """

    asset: Asset
    quantity: Decimal
    average_buy_price: Decimal
    current_price: Decimal
    currency: Currency = Currency.ARS
    target_weight_pct: Decimal | None = None
    price_scale_unverified: bool = False

    def __post_init__(self) -> None:
        self.quantity = _to_decimal(self.quantity)
        self.average_buy_price = _to_decimal(self.average_buy_price)
        self.current_price = _to_decimal(self.current_price)
        if self.target_weight_pct is not None:
            self.target_weight_pct = _to_decimal(self.target_weight_pct)

    @property
    def total_cost(self) -> Decimal:
        """Total historical acquisition cost."""
        return gross_amount(self.quantity, self.average_buy_price, self.asset.price_unit)

    @property
    def market_value(self) -> Decimal:
        """Current market valuation in holding currency."""
        return gross_amount(self.quantity, self.current_price, self.asset.price_unit)

    @property
    def unrealized_pnl(self) -> Decimal:
        """Nominal unrealized profit and loss."""
        return self.market_value - self.total_cost

    @property
    def unrealized_pnl_pct(self) -> Decimal:
        """Percentage unrealized return on investment."""
        if self.total_cost <= Decimal("0"):
            return Decimal("0.00")
        return _q2((self.unrealized_pnl / self.total_cost) * _HUNDRED)


@dataclass
class Portfolio:
    """
    Pure domain representation of an investment portfolio.
    Provides deterministic Decimal aggregation and weight calculations.
    """

    id: str | None = None
    name: str = "Portafolio Principal"
    investor_profile: InvestorProfile = InvestorProfile.MODERATE
    holdings: list[Holding] = field(default_factory=list)
    cash_balance_ars: Decimal = Decimal("0")
    cash_balance_usd: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        self.cash_balance_ars = _to_decimal(self.cash_balance_ars)
        self.cash_balance_usd = _to_decimal(self.cash_balance_usd)

    def total_value_ars(self, fx_ccl: Decimal | float | int = Decimal("1")) -> Decimal:
        """
        Consolidates the entire portfolio market value in ARS (Pesos).
        Converts USD holdings and cash using the implicit/reference CCL rate.
        """
        fx = _to_decimal(fx_ccl)
        total = self.cash_balance_ars + (self.cash_balance_usd * fx)
        for h in self.holdings:
            val = h.market_value
            if h.currency in {Currency.USD, Currency.USD_CCL, Currency.USD_MEP}:
                val *= fx
            total += val
        return _q2(total)

    def total_value_usd(self, fx_ccl: Decimal | float | int = Decimal("1")) -> Decimal:
        """
        Consolidates the entire portfolio market value in USD.
        """
        fx = _to_decimal(fx_ccl)
        total_ars = self.total_value_ars(fx)
        if fx <= Decimal("0"):
            return Decimal("0.00")
        return _q2(total_ars / fx)

    def get_holding_weights(
        self, fx_ccl: Decimal | float | int = Decimal("1")
    ) -> dict[str, Decimal]:
        """
        Calculates the percentage weight (%) of each holding relative to total portfolio value.
        """
        fx = _to_decimal(fx_ccl)
        tot_ars = self.total_value_ars(fx)
        if tot_ars <= Decimal("0"):
            return {h.asset.ticker: Decimal("0.00") for h in self.holdings}

        weights: dict[str, Decimal] = {}
        for h in self.holdings:
            val_ars = h.market_value
            if h.currency in {Currency.USD, Currency.USD_CCL, Currency.USD_MEP}:
                val_ars *= fx
            weight = (val_ars / tot_ars) * _HUNDRED
            weights[h.asset.ticker] = _q2(weight)

        return weights

    def get_sector_allocation(
        self, fx_ccl: Decimal | float | int = Decimal("1")
    ) -> dict[Sector, Decimal]:
        """
        Calculates percentage allocation by economic sector.
        """
        fx = _to_decimal(fx_ccl)
        tot_ars = self.total_value_ars(fx)
        if tot_ars <= Decimal("0"):
            return {}

        sector_totals: dict[Sector, Decimal] = {}
        for h in self.holdings:
            val_ars = h.market_value
            if h.currency in {Currency.USD, Currency.USD_CCL, Currency.USD_MEP}:
                val_ars *= fx
            sec = h.asset.sector
            sector_totals[sec] = sector_totals.get(sec, Decimal("0")) + val_ars

        return {sec: _q2((val / tot_ars) * _HUNDRED) for sec, val in sector_totals.items()}

    def get_asset_type_allocation(
        self, fx_ccl: Decimal | float | int = Decimal("1")
    ) -> dict[AssetType, Decimal]:
        """
        Calculates percentage allocation by asset type (Equity, CEDEAR, Bonds, etc.).
        """
        fx = _to_decimal(fx_ccl)
        tot_ars = self.total_value_ars(fx)
        if tot_ars <= Decimal("0"):
            return {}

        type_totals: dict[AssetType, Decimal] = {}
        for h in self.holdings:
            val_ars = h.market_value
            if h.currency in {Currency.USD, Currency.USD_CCL, Currency.USD_MEP}:
                val_ars *= fx
            t = h.asset.asset_type
            type_totals[t] = type_totals.get(t, Decimal("0")) + val_ars

        return {t: _q2((val / tot_ars) * _HUNDRED) for t, val in type_totals.items()}

    @property
    def fixed_income_weight_pct(self) -> Decimal:
        """Convenience calculation for fixed income exposure."""
        alloc = self.get_asset_type_allocation()
        return _q2(
            alloc.get(AssetType.BOND_SOVEREIGN, Decimal("0"))
            + alloc.get(AssetType.BOND_CORPORATE, Decimal("0"))
            + alloc.get(AssetType.TREASURY_BILL, Decimal("0"))
        )

    @property
    def equity_weight_pct(self) -> Decimal:
        """Convenience calculation for total equity exposure (Acciones + CEDEARs)."""
        alloc = self.get_asset_type_allocation()
        return _q2(
            alloc.get(AssetType.EQUITY, Decimal("0")) + alloc.get(AssetType.CEDEAR, Decimal("0"))
        )
