"""Unit tests for the pure cash movement rule."""

from decimal import Decimal

import pytest
from app.domain.services.cash_movement import (
    CashDirection,
    CashLimitExceededError,
    apply_cash_movement,
)
from app.domain.services.order_settlement import InsufficientCashError

pytestmark = pytest.mark.unit


def test_deposit_and_withdrawal_are_exact() -> None:
    cash = Decimal("0.10000001")

    after_deposit = apply_cash_movement(CashDirection.DEPOSIT, Decimal("0.2"), cash)
    after_withdrawal = apply_cash_movement(CashDirection.WITHDRAW, Decimal("0.2"), after_deposit)

    assert after_deposit == Decimal("0.30000001")
    assert after_withdrawal == cash


def test_withdrawing_the_whole_balance_leaves_zero() -> None:
    assert apply_cash_movement(CashDirection.WITHDRAW, Decimal("50"), Decimal("50")) == 0


def test_overdraft_is_rejected() -> None:
    with pytest.raises(InsufficientCashError, match="disponible 50"):
        apply_cash_movement(CashDirection.WITHDRAW, Decimal("50.00000001"), Decimal("50"))


def test_balance_above_the_column_limit_is_rejected() -> None:
    with pytest.raises(CashLimitExceededError):
        apply_cash_movement(CashDirection.DEPOSIT, Decimal("1"), Decimal("999999999999"))


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity"])
def test_non_positive_or_non_finite_amount_is_rejected(amount: str) -> None:
    with pytest.raises(ValueError, match="positive"):
        apply_cash_movement(CashDirection.DEPOSIT, Decimal(amount), Decimal("50"))
