"""
Custom SQLAlchemy TypeDecorator enforcing exact Decimal storage on Numeric(20, 8)
accounting columns (L-01, ADR-0008, I1).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import Numeric
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

MAX_EXACT_ABS: Decimal = Decimal("1000000000000")  # 10^12 ceiling for Numeric(20, 8)
MAX_EXACT_SCALE: int = 8
_EXACT_QUANTUM: Decimal = Decimal(1).scaleb(-MAX_EXACT_SCALE)  # Decimal("1E-8")


class ExactNumeric(TypeDecorator[Decimal]):
    """
    SQLAlchemy type backed by ``NUMERIC(20, 8)`` that rejects ``float``, ``bool``,
    ``str``, non-finite values, scale > 8 decimals, and ``abs(value) >= 10^12`` on bind.

    Never rounds silently: callers must quantize before persisting (I1, I2).
    """

    impl = Numeric(20, 8)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect | None) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("Boolean value is not permitted for ExactNumeric column.")
        if isinstance(value, float):
            raise ValueError(
                f"Float value ({value!r}) is not permitted for ExactNumeric column; "
                "convert explicitly with Decimal(str(x)) and quantize first."
            )
        if isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, Decimal):
            dec = value
        else:
            raise ValueError(
                f"Unsupported type '{type(value).__name__}' for ExactNumeric column; "
                "expected Decimal, int, or None."
            )

        if not dec.is_finite():
            raise ValueError(f"Non-finite Decimal ({dec!r}) is not permitted for ExactNumeric.")

        # Magnitude first: quantize() raises InvalidOperation (not ValueError) on huge values.
        if abs(dec) >= MAX_EXACT_ABS:
            raise ValueError(
                f"Decimal value {dec} exceeds Numeric(20, 8) limit (|v| < {MAX_EXACT_ABS})."
            )

        # Compare by value, not by exponent: Decimal("1.000000000") fits in 8 decimals.
        if dec != dec.quantize(_EXACT_QUANTUM):
            raise ValueError(
                f"Decimal value {dec} exceeds maximum scale of {MAX_EXACT_SCALE} decimal places."
            )

        return dec

    def process_result_value(self, value: Any, dialect: Dialect | None) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))
