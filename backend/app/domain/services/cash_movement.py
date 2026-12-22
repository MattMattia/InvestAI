"""Pure Decimal rule for deposits and withdrawals of portfolio cash (no framework imports)."""

from __future__ import annotations

from decimal import Decimal
from enum import Enum

from app.domain.services.order_settlement import MAX_EXACT_ABS, InsufficientCashError


class CashDirection(str, Enum):
    """Whether a movement adds cash to the portfolio or takes it out."""

    DEPOSIT = "DEPOSIT"
    WITHDRAW = "WITHDRAW"


class CashLimitExceededError(ValueError):
    """Raised when a deposit would exceed the largest balance the ledger stores (HTTP 422)."""


def apply_cash_movement(direction: CashDirection, amount: Decimal, cash: Decimal) -> Decimal:
    """Return the balance after the movement; the caller must read ``cash`` under the lock."""
    if not amount.is_finite() or amount <= 0:
        raise ValueError("The movement amount must be finite and strictly positive.")

    if direction is CashDirection.WITHDRAW:
        if amount > cash:
            raise InsufficientCashError(
                f"Fondos insuficientes: requerido {amount:f}, disponible {cash:f}."
            )
        return cash - amount

    new_cash = cash + amount
    if new_cash >= MAX_EXACT_ABS:
        raise CashLimitExceededError(
            f"El saldo resultante excede el límite permitido (< {MAX_EXACT_ABS})."
        )
    return new_cash
