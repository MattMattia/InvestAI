"""
Unit tests for L-01 monetary precision contracts (T-1.1.2 RED -> T-1.1.3 GREEN).

Covers:
- ExactNumeric TypeDecorator bind validation (rejects float, bool, str, non-finite, >8 decimals, >=10^12)
- Annotated Pydantic decimal types in app.schemas.decimal_types
- Pure Decimal order settlement in app.domain.services.order_settlement
  (exact BYMA 0.705% fee rounding per component, half-up vs half-even, min-amount sell fee bound,
  average_buy_price stored at 1e-8, insufficient cash/holding rejections, >= 10^12 rejection)
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError


class TestExactNumericContract:
    """Contract tests for app.core.db_types.ExactNumeric."""

    def test_accepts_none_decimal_and_int(self) -> None:
        from app.core.db_types import ExactNumeric

        col_type = ExactNumeric()
        assert col_type.process_bind_param(None, None) is None
        assert col_type.process_bind_param(0, None) == Decimal("0")
        assert col_type.process_bind_param(42, None) == Decimal("42")
        assert col_type.process_bind_param(Decimal("1234567890.12345678"), None) == Decimal(
            "1234567890.12345678"
        )
        assert col_type.process_bind_param(Decimal("-999999999999.99999999"), None) == Decimal(
            "-999999999999.99999999"
        )

    @pytest.mark.parametrize(
        "trailing_zero_value",
        [
            Decimal("1.000000000"),
            Decimal("1.123456780"),
            Decimal("-0.000000000"),
            Decimal("999999999999.99999999000"),
            Decimal("1E-9") * 0,
        ],
    )
    def test_accepts_trailing_zeros_beyond_scale_8(self, trailing_zero_value: Decimal) -> None:
        """A value that fits in 8 decimals is valid however many trailing zeros it carries."""
        from app.core.db_types import ExactNumeric

        stored = ExactNumeric().process_bind_param(trailing_zero_value, None)
        assert stored == trailing_zero_value

    @pytest.mark.parametrize(
        "bad_value",
        [Decimal("1E+30"), Decimal("-1E+30"), Decimal("1E-30"), Decimal("1.000000001")],
    )
    def test_out_of_range_decimals_raise_value_error_not_arithmetic_error(
        self, bad_value: Decimal
    ) -> None:
        from app.core.db_types import ExactNumeric

        with pytest.raises(ValueError):
            ExactNumeric().process_bind_param(bad_value, None)

    @pytest.mark.parametrize(
        "bad_value",
        [
            1.5,
            0.0,
            True,
            False,
            "100.00",
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            Decimal("1.123456789"),
            Decimal("0.000000001"),
            Decimal("1000000000000"),
            Decimal("-1000000000000"),
        ],
    )
    def test_rejects_invalid_bind_values(self, bad_value: object) -> None:
        from app.core.db_types import ExactNumeric

        col_type = ExactNumeric()
        with pytest.raises(ValueError):
            col_type.process_bind_param(bad_value, None)


class TestFloatLiteralsNeverReachMonetaryColumns:
    """Audit guard: a ``float`` literal in a WHERE on any of the 10 Numeric columns fails loudly."""

    @staticmethod
    def _columns() -> list[Any]:
        import app.models  # noqa: F401 - register ORM metadata
        from app.models.asset import AssetModel
        from app.models.holding import HoldingModel
        from app.models.portfolio import PortfolioModel
        from app.models.rebalance_order import RebalanceOrderModel

        return [
            PortfolioModel.cash_balance_ars,
            PortfolioModel.cash_balance_usd,
            HoldingModel.quantity,
            HoldingModel.average_buy_price,
            HoldingModel.current_price,
            RebalanceOrderModel.current_weight,
            RebalanceOrderModel.target_weight,
            RebalanceOrderModel.delta_amount,
            RebalanceOrderModel.price_used,
            AssetModel.cedear_ratio,
        ]

    def test_ten_monetary_columns_are_audited(self) -> None:
        assert len(self._columns()) == 10

    def test_float_literal_comparison_is_rejected_and_decimal_is_accepted(self) -> None:
        import sqlalchemy as sa
        from app.core.database import Base

        engine = sa.create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with engine.connect() as conn:
                for column in self._columns():
                    with pytest.raises(sa.exc.StatementError, match="Float value"):
                        conn.execute(sa.select(column).where(column > 1.5))
                    conn.execute(sa.select(column).where(column > Decimal("1.5")))
        finally:
            engine.dispose()


class TestDecimalAnnotatedTypes:
    """Contract tests for app.schemas.decimal_types Annotated validators."""

    def test_accepts_json_number_and_string_within_limits(self) -> None:
        from app.schemas.decimal_types import NonNegativeMoney, PositivePrice, PositiveQuantity

        class Sample(BaseModel):
            cash: NonNegativeMoney
            price: PositivePrice
            qty: PositiveQuantity

        m_num = Sample(cash=0, price=100.1, qty=5)
        assert m_num.cash == Decimal("0")
        assert m_num.price == Decimal("100.1")
        assert m_num.qty == Decimal("5")

        m_str = Sample(cash="1234567890.12345678", price="0.00000001", qty="10.5")
        assert m_str.cash == Decimal("1234567890.12345678")
        assert m_str.price == Decimal("0.00000001")
        assert m_str.qty == Decimal("10.5")

    @pytest.mark.parametrize(
        "field,bad_value",
        [
            ("cash", -0.01),
            ("cash", "1.123456789"),
            ("cash", float("inf")),
            ("cash", float("nan")),
            ("cash", True),
            ("cash", "1000000000000"),
            ("price", 0),
            ("price", -1),
            ("price", "0.000000001"),
            ("qty", 0),
            ("qty", -5),
            ("qty", "1000000000000"),
        ],
    )
    def test_rejects_invalid_inputs(self, field: str, bad_value: object) -> None:
        from app.schemas.decimal_types import NonNegativeMoney, PositivePrice, PositiveQuantity

        class Sample(BaseModel):
            cash: NonNegativeMoney = Decimal("10")
            price: PositivePrice = Decimal("10")
            qty: PositiveQuantity = Decimal("1")

        with pytest.raises(ValidationError):
            Sample(**{field: bad_value})


class TestOrderSettlementPure:
    """Contract tests for app.domain.services.order_settlement.settle_order."""

    def test_buy_3_at_1234_57_exact_byma_fees(self) -> None:
        from app.domain.services.order_settlement import settle_order

        result = settle_order(
            side="BUY",
            quantity=3,
            price=Decimal("1234.57"),
            cash=Decimal("10000.00"),
            held_quantity=Decimal("0"),
            held_average_price=Decimal("0"),
        )
        assert result.gross == Decimal("3703.71")
        assert result.broker_fee == Decimal("18.52")
        assert result.broker_vat == Decimal("3.89")
        assert result.market_fee == Decimal("3.70")
        assert result.total_fees == Decimal("26.11")
        assert result.net_amount == Decimal("3729.82")
        assert result.new_cash == Decimal("6270.18")
        assert result.new_quantity == Decimal("3")
        assert result.new_average_price == Decimal("1234.57000000")

    def test_buy_half_up_rounding_differs_from_bankers_round(self) -> None:
        """gross=5.00 -> broker_fee=0.025 must round HALF_UP to 0.03 (not 0.02)."""
        from app.domain.services.order_settlement import settle_order

        result = settle_order(
            side="BUY",
            quantity=1,
            price=Decimal("5.00"),
            cash=Decimal("100.00"),
            held_quantity=Decimal("0"),
            held_average_price=Decimal("0"),
        )
        assert result.gross == Decimal("5.00")
        assert result.broker_fee == Decimal("0.03")
        assert result.broker_vat == Decimal("0.01")
        assert result.market_fee == Decimal("0.01")
        assert result.total_fees == Decimal("0.05")
        assert result.net_amount == Decimal("5.05")
        assert result.new_cash == Decimal("94.95")

    @pytest.mark.parametrize(
        "price",
        [Decimal("0.01"), Decimal("1.00"), Decimal("2.00"), Decimal("5.00"), Decimal("100.00")],
    )
    def test_sell_fees_never_exceed_gross_at_minimum_amounts(self, price: Decimal) -> None:
        from app.domain.services.order_settlement import settle_order

        result = settle_order(
            side="SELL",
            quantity=1,
            price=price,
            cash=Decimal("0.00"),
            held_quantity=Decimal("1"),
            held_average_price=price,
        )
        assert result.total_fees <= result.gross
        assert result.net_amount == result.gross - result.total_fees
        assert result.net_amount >= Decimal("0.00")
        assert result.new_cash == result.net_amount
        assert result.new_quantity == Decimal("0")

    def test_average_buy_price_persisted_at_1e_8_scale(self) -> None:
        from app.domain.services.order_settlement import settle_order

        # (1 * 10 + 2 * 11) / 3 = 32 / 3 = 10.66666667
        result = settle_order(
            side="BUY",
            quantity=2,
            price=Decimal("11"),
            cash=Decimal("100.00"),
            held_quantity=Decimal("1"),
            held_average_price=Decimal("10"),
        )
        assert result.new_average_price == Decimal("10.66666667")

    def test_rejects_underfunded_buy_and_oversold_or_unheld_sell(self) -> None:
        from app.domain.services.order_settlement import (
            InsufficientCashError,
            InsufficientHoldingError,
            InvalidOrderError,
            settle_order,
        )

        with pytest.raises(InsufficientCashError):
            settle_order(
                side="BUY",
                quantity=1,
                price=Decimal("100.00"),
                cash=Decimal("100.00"),  # short by 0.71 fees
                held_quantity=Decimal("0"),
                held_average_price=Decimal("0"),
            )

        with pytest.raises(InsufficientHoldingError):
            settle_order(
                side="SELL",
                quantity=1,
                price=Decimal("100.00"),
                cash=Decimal("0"),
                held_quantity=Decimal("0"),
                held_average_price=Decimal("0"),
            )

        with pytest.raises(InsufficientHoldingError):
            settle_order(
                side="SELL",
                quantity=5,
                price=Decimal("100.00"),
                cash=Decimal("0"),
                held_quantity=Decimal("4"),
                held_average_price=Decimal("90"),
            )

        with pytest.raises(InvalidOrderError):
            settle_order(
                side="BUY",
                quantity=0,
                price=Decimal("100.00"),
                cash=Decimal("1000"),
                held_quantity=Decimal("0"),
                held_average_price=Decimal("0"),
            )

        with pytest.raises(InvalidOrderError):
            settle_order(
                side="BUY",
                quantity=1_000_000,
                price=Decimal("1000000"),  # 10^12 overflow
                cash=Decimal("999999999999"),
                held_quantity=Decimal("0"),
                held_average_price=Decimal("0"),
            )


class TestMonetaryPropertiesHypothesis:
    """Property-based tests with Hypothesis for ExactNumeric and settle_order."""

    @given(
        val=st.decimals(
            min_value=Decimal("-999999999999.99999999"),
            max_value=Decimal("999999999999.99999999"),
            places=8,
            allow_nan=False,
            allow_infinity=False,
        )
    )
    def test_exact_numeric_roundtrip_property(self, val: Decimal) -> None:
        from app.core.db_types import ExactNumeric

        col = ExactNumeric()
        bound = col.process_bind_param(val, None)
        assert isinstance(bound, Decimal)
        assert bound == val
        assert col.process_result_value(bound, None) == val

    @given(val=st.floats(allow_nan=True, allow_infinity=True))
    def test_exact_numeric_always_rejects_floats(self, val: float) -> None:
        from app.core.db_types import ExactNumeric

        col = ExactNumeric()
        with pytest.raises(ValueError):
            col.process_bind_param(val, None)

    @given(
        quantity=st.integers(min_value=1, max_value=10_000),
        price=st.decimals(
            min_value=Decimal("0.01"),
            max_value=Decimal("100000.00"),
            places=2,
            allow_nan=False,
            allow_infinity=False,
        ),
        held_qty=st.decimals(
            min_value=Decimal("0"),
            max_value=Decimal("100000"),
            places=4,
            allow_nan=False,
            allow_infinity=False,
        ),
        held_avg=st.decimals(
            min_value=Decimal("0"),
            max_value=Decimal("100000"),
            places=4,
            allow_nan=False,
            allow_infinity=False,
        ),
    )
    def test_buy_settlement_conservation_property(
        self, quantity: int, price: Decimal, held_qty: Decimal, held_avg: Decimal
    ) -> None:
        from app.domain.services.order_settlement import settle_order

        initial_cash = Decimal("5000000000.00")
        res = settle_order(
            side="BUY",
            quantity=quantity,
            price=price,
            cash=initial_cash,
            held_quantity=held_qty,
            held_average_price=held_avg,
        )
        assert res.total_fees == res.broker_fee + res.broker_vat + res.market_fee
        assert res.net_amount == res.gross + res.total_fees
        assert res.new_cash + res.net_amount == initial_cash
        assert res.new_quantity == held_qty + Decimal(quantity)
        assert res.new_average_price >= Decimal("0")

    @given(
        quantity=st.integers(min_value=1, max_value=10_000),
        extra_held=st.decimals(
            min_value=Decimal("0"),
            max_value=Decimal("10000"),
            places=4,
            allow_nan=False,
            allow_infinity=False,
        ),
        price=st.decimals(
            min_value=Decimal("0.01"),
            max_value=Decimal("100000.00"),
            places=2,
            allow_nan=False,
            allow_infinity=False,
        ),
        initial_cash=st.decimals(
            min_value=Decimal("0"),
            max_value=Decimal("1000000.00"),
            places=2,
            allow_nan=False,
            allow_infinity=False,
        ),
    )
    def test_sell_settlement_conservation_and_non_negative_net_property(
        self, quantity: int, extra_held: Decimal, price: Decimal, initial_cash: Decimal
    ) -> None:
        from app.domain.services.order_settlement import settle_order

        held_qty = Decimal(quantity) + extra_held
        res = settle_order(
            side="SELL",
            quantity=quantity,
            price=price,
            cash=initial_cash,
            held_quantity=held_qty,
            held_average_price=price,
        )
        assert res.total_fees == res.broker_fee + res.broker_vat + res.market_fee
        assert res.total_fees <= res.gross
        assert res.net_amount == res.gross - res.total_fees
        assert res.net_amount >= Decimal("0.00")
        assert res.new_cash == initial_cash + res.net_amount
        assert res.new_quantity == extra_held
