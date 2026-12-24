"""
Pure deterministic Decimal order settlement and currency resolution (L-01, ADR-0008).

Framework-free domain module (no FastAPI, SQLAlchemy, or HTTP imports).
Implements exact BYMA settlement frictions without slippage:
- ALyC broker commission: 0.50% rounded HALF_UP to 0.01
- VAT (IVA): 21% applied on the already-rounded ALyC commission, rounded HALF_UP to 0.01
- BYMA/CNV market rights: 0.10% rounded HALF_UP to 0.01
- Total nominal friction: 0.705% (sum of the three rounded components)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext

from app.domain.models.asset import VALID_PRICE_UNITS, gross_amount

USD_NATIVE_TICKERS: frozenset[str] = frozenset({"AL30D", "GD30D", "AE38D", "AL35D", "GD35D"})

MONEY_SCALE: Decimal = Decimal("0.01")
EXACT_SCALE: Decimal = Decimal("0.00000001")
MAX_EXACT_ABS: Decimal = Decimal("1000000000000")  # 10^12
INTERMEDIATE_PRECISION: int = 38

ALYC_FEE_RATE: Decimal = Decimal("0.005")
VAT_RATE: Decimal = Decimal("0.21")
BYMA_MARKET_FEE_RATE: Decimal = Decimal("0.001")


class OrderSettlementError(ValueError):
    """Base error for domain order settlement validation/business failures."""


class InsufficientCashError(OrderSettlementError):
    """Raised when a BUY order requires more cash than available in settlement currency (HTTP 409)."""


class InsufficientHoldingError(OrderSettlementError):
    """Raised when a SELL order exceeds held quantity or the holding does not exist (HTTP 409)."""


class InvalidOrderError(OrderSettlementError):
    """Raised when order inputs or computed settlement amounts violate invariants (HTTP 422)."""


class LimitNotReachedError(OrderSettlementError):
    """Raised when a LIMIT order does not cross the current server real price (HTTP 409)."""

    def __init__(self, side: str, real_price: Decimal, limit_price: Decimal) -> None:
        self.side = side
        self.real_price = real_price
        self.limit_price = limit_price
        super().__init__(
            f"Limit price not reached: real_price={real_price}, {side} @ {limit_price}."
        )


@dataclass(frozen=True)
class SettlementResult:
    """Exact Decimal accounting outcome of settling a single integer-share order."""

    gross: Decimal
    broker_fee: Decimal
    broker_vat: Decimal
    market_fee: Decimal
    total_fees: Decimal
    net_amount: Decimal
    new_cash: Decimal
    new_quantity: Decimal
    new_average_price: Decimal


def resolve_settlement_currency(ticker: str, asset_currency: str | None = None) -> str:
    """
    Resolve settlement currency ('USD' or 'ARS') server-side from ticker and asset/holding currency.
    """
    clean_ticker = (ticker or "").strip().upper()
    if clean_ticker in USD_NATIVE_TICKERS:
        return "USD"
    if (asset_currency or "").strip().upper() == "USD":
        return "USD"
    return "ARS"


def _check_decimal_input(value: Decimal, name: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise InvalidOrderError(f"'{name}' must be a Decimal.")
    if not value.is_finite():
        raise InvalidOrderError(f"'{name}' must be finite.")
    if abs(value) >= MAX_EXACT_ABS:
        raise InvalidOrderError(f"'{name}' exceeds maximum allowed magnitude (< {MAX_EXACT_ABS}).")
    if allow_zero:
        if value < Decimal("0"):
            raise InvalidOrderError(f"'{name}' cannot be negative.")
    else:
        if value <= Decimal("0"):
            raise InvalidOrderError(f"'{name}' must be strictly positive (> 0).")
    return value


def _check_computed_bound(value: Decimal, name: str) -> Decimal:
    if not value.is_finite() or abs(value) >= MAX_EXACT_ABS:
        raise InvalidOrderError(
            f"Computed '{name}' ({value}) exceeds maximum allowed magnitude (< {MAX_EXACT_ABS})."
        )
    return value


def _normalize_zero(value: Decimal, scale: Decimal) -> Decimal:
    return Decimal("0").quantize(scale) if value == Decimal("0") else value


def compute_order_fees(gross: Decimal) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """
    Compute exact rounded BYMA fees for a positive gross trade amount:
    returns (broker_fee, broker_vat, market_fee, total_fees).
    """
    with localcontext() as ctx:
        ctx.prec = INTERMEDIATE_PRECISION
        broker_fee = _normalize_zero(
            (gross * ALYC_FEE_RATE).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP), MONEY_SCALE
        )
        broker_vat = _normalize_zero(
            (broker_fee * VAT_RATE).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP), MONEY_SCALE
        )
        market_fee = _normalize_zero(
            (gross * BYMA_MARKET_FEE_RATE).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP),
            MONEY_SCALE,
        )
        total_fees = _normalize_zero(broker_fee + broker_vat + market_fee, MONEY_SCALE)
    return broker_fee, broker_vat, market_fee, total_fees


def resolve_execution_fill_price(
    *,
    order_type: str,
    side: str,
    real_price: Decimal,
    limit_price: Decimal | None = None,
    client_price: Decimal | None = None,
) -> Decimal:
    """
    Determine the authoritative server-side fill price for MARKET and LIMIT orders.

    - MARKET always ignores client_price and settles at real_price.
    - LIMIT executes only if BUY with real_price <= limit_price or SELL with real_price >= limit_price;
      when crossed, it settles at real_price (limit price or better).
    """
    _ = client_price  # Explicitly ignored: client-supplied prices never settle MARKET orders.
    clean_type = (order_type or "MARKET").strip().upper()
    clean_side = (side or "").strip().upper()
    if clean_side not in {"BUY", "SELL"}:
        raise InvalidOrderError(f"Unsupported order side: {side!r}.")
    real_dec = _check_decimal_input(real_price, "real_price", allow_zero=False)

    if clean_type == "MARKET":
        return real_dec
    if clean_type != "LIMIT":
        raise InvalidOrderError(f"Unsupported order type: {order_type!r}.")
    if limit_price is None:
        raise InvalidOrderError("LIMIT order requires a strictly positive limit_price.")
    limit_dec = _check_decimal_input(limit_price, "limit_price", allow_zero=False)

    if clean_side == "BUY" and real_dec > limit_dec:
        raise LimitNotReachedError(clean_side, real_dec, limit_dec)
    if clean_side == "SELL" and real_dec < limit_dec:
        raise LimitNotReachedError(clean_side, real_dec, limit_dec)
    return real_dec


def settle_order(
    side: str,
    quantity: int,
    price: Decimal,
    cash: Decimal,
    held_quantity: Decimal,
    held_average_price: Decimal,
    price_unit: int = 1,
) -> SettlementResult:
    """
    Pure deterministic Decimal settlement for sequential order execution (I2, I3, I4).

    - BUY: rejects with InsufficientCashError if cash < gross + total_fees.
      Weighted average buy price is persisted at 1e-8 (ROUND_HALF_UP).
    - SELL: rejects with InsufficientHoldingError if held_quantity < quantity.
      net_amount = gross - total_fees (without max(0, ...); total_fees <= gross for all gross > 0).
      Position closes when new_quantity == 0.
    """
    clean_side = (side or "").strip().upper()
    if clean_side not in {"BUY", "SELL"}:
        raise InvalidOrderError(f"Unsupported order side: {side!r}.")

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise InvalidOrderError("Order quantity must be a strictly positive integer.")

    qty_dec = Decimal(quantity)
    if qty_dec >= MAX_EXACT_ABS:
        raise InvalidOrderError(
            f"Order quantity exceeds maximum allowed magnitude (< {MAX_EXACT_ABS})."
        )

    if isinstance(price_unit, bool) or price_unit not in VALID_PRICE_UNITS:
        raise InvalidOrderError(f"price_unit must be 1 or 100, got {price_unit!r}.")

    price_dec = _check_decimal_input(price, "price", allow_zero=False)
    cash_dec = _check_decimal_input(cash, "cash", allow_zero=True)
    held_qty_dec = _check_decimal_input(held_quantity, "held_quantity", allow_zero=True)
    held_avg_dec = _check_decimal_input(held_average_price, "held_average_price", allow_zero=True)

    with localcontext() as ctx:
        ctx.prec = INTERMEDIATE_PRECISION

        raw_gross = gross_amount(qty_dec, price_dec, price_unit)
        _check_computed_bound(raw_gross, "gross")
        gross = _normalize_zero(
            raw_gross.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP), MONEY_SCALE
        )
        _check_computed_bound(gross, "gross")
        if gross <= Decimal("0"):
            raise InvalidOrderError("Computed gross amount must be strictly positive (> 0.00).")

        broker_fee, broker_vat, market_fee, total_fees = compute_order_fees(gross)

        if clean_side == "BUY":
            net_amount = _check_computed_bound(gross + total_fees, "net_amount")
            if cash_dec < net_amount:
                raise InsufficientCashError(
                    f"Fondos insuficientes: requerido {net_amount}, disponible {cash_dec}."
                )
            new_cash = _check_computed_bound(cash_dec - net_amount, "new_cash")
            new_quantity = _check_computed_bound(
                (held_qty_dec + qty_dec).quantize(EXACT_SCALE, rounding=ROUND_HALF_UP),
                "new_quantity",
            )
            total_cost = (held_qty_dec * held_avg_dec) + (qty_dec * price_dec)
            new_average_price = _check_computed_bound(
                (total_cost / new_quantity).quantize(EXACT_SCALE, rounding=ROUND_HALF_UP),
                "new_average_price",
            )
            return SettlementResult(
                gross=gross,
                broker_fee=broker_fee,
                broker_vat=broker_vat,
                market_fee=market_fee,
                total_fees=total_fees,
                net_amount=net_amount,
                new_cash=new_cash,
                new_quantity=new_quantity,
                new_average_price=new_average_price,
            )

        # SELL
        if held_qty_dec < qty_dec:
            raise InsufficientHoldingError(
                f"Tenencia insuficiente para vender {qty_dec}: disponible {held_qty_dec}."
            )
        net_amount = _normalize_zero(gross - total_fees, MONEY_SCALE)
        new_cash = _check_computed_bound(cash_dec + net_amount, "new_cash")
        new_quantity = _normalize_zero(
            (held_qty_dec - qty_dec).quantize(EXACT_SCALE, rounding=ROUND_HALF_UP),
            EXACT_SCALE,
        )
        if new_quantity == Decimal("0"):
            new_average_price = Decimal("0").quantize(EXACT_SCALE)
        else:
            new_average_price = held_avg_dec.quantize(EXACT_SCALE, rounding=ROUND_HALF_UP)

        return SettlementResult(
            gross=gross,
            broker_fee=broker_fee,
            broker_vat=broker_vat,
            market_fee=market_fee,
            total_fees=total_fees,
            net_amount=net_amount,
            new_cash=new_cash,
            new_quantity=new_quantity,
            new_average_price=new_average_price,
        )
