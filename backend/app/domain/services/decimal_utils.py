"""
Framework-free Decimal coercion shared by the ledger paths (L-01, ADR-0008).
"""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Any


def coerce_finite_decimal(value: Any, field_name: str) -> Decimal:
    """
    Convert `value` into a finite `Decimal`, going through `str` for floats.

    Raises `ValueError` for `None`, booleans, non-finite values, unparseable strings and
    unsupported types.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Boolean or None value is not permitted for '{field_name}'")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float is not permitted for '{field_name}'")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        try:
            dec = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal string for '{field_name}'") from exc
    else:
        raise ValueError(f"Unsupported type '{type(value).__name__}' for '{field_name}'")

    if not dec.is_finite():
        raise ValueError(f"Non-finite Decimal is not permitted for '{field_name}'")
    return dec
