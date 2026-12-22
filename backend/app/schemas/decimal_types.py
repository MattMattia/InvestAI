"""
Shared Pydantic v2 Annotated Decimal types enforcing L-01 / ADR-0008 REST validation rules (I4).

Accepts JSON numbers (e.g. 100.1) or decimal strings, converts via str, and rejects:
- booleans, non-finite values (NaN, Infinity, -Infinity)
- more than 8 decimal places
- values with abs >= 10^12
- sign violations (negative / non-positive) according to the field role
"""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import BeforeValidator

MAX_EXACT_ABS: Decimal = Decimal("1000000000000")  # 10^12
MAX_EXACT_SCALE: int = 8


def _parse_decimal(
    value: Any,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    max_value: Decimal | None = None,
    max_scale: int | None = MAX_EXACT_SCALE,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("El valor numérico no puede ser booleano ni nulo.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("El valor numérico debe ser finito (no NaN ni Infinity).")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("El valor numérico no puede estar vacío.")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Formato decimal inválido: {value!r}.") from exc
    else:
        raise ValueError(f"Tipo no soportado para campo decimal: {type(value).__name__}.")

    if not dec.is_finite():
        raise ValueError("El valor decimal debe ser finito (no NaN ni Infinity).")

    if max_scale is not None:
        exp = dec.as_tuple().exponent
        if isinstance(exp, int) and exp < -max_scale:
            raise ValueError(f"No se permiten más de {max_scale} decimales (recibido: {dec}).")

    if abs(dec) >= MAX_EXACT_ABS:
        raise ValueError(f"El valor {dec} excede el límite permitido (< {MAX_EXACT_ABS}).")

    if not allow_negative and dec < Decimal("0"):
        raise ValueError("El valor no puede ser negativo.")
    if not allow_zero and dec <= Decimal("0"):
        raise ValueError("El valor debe ser estrictamente positivo (> 0).")
    if max_value is not None and dec > max_value:
        raise ValueError(f"El valor no puede superar {max_value}.")

    return dec


def _parse_optional_decimal(
    value: Any,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    max_value: Decimal | None = None,
    max_scale: int | None = MAX_EXACT_SCALE,
) -> Decimal | None:
    if value is None:
        return None
    return _parse_decimal(
        value,
        allow_negative=allow_negative,
        allow_zero=allow_zero,
        max_value=max_value,
        max_scale=max_scale,
    )


def _parse_positive_order_shares(value: Any) -> int:
    """Orders accept strictly positive integer shares only (rejects 0.4, 2.5, bool, >= 10^12)."""
    if isinstance(value, bool) or value is None:
        raise ValueError("La cantidad debe ser un número entero positivo.")
    dec = _parse_decimal(value, allow_negative=False, allow_zero=False)
    if dec != dec.to_integral_value():
        raise ValueError(f"La cantidad de la orden debe ser entera (recibido: {value}).")
    return int(dec)


ExactDecimal = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=True, allow_zero=True)),
]

NonNegativeMoney = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=False, allow_zero=True)),
]

OptionalNonNegativeMoney = Annotated[
    Decimal | None,
    BeforeValidator(lambda v: _parse_optional_decimal(v, allow_negative=False, allow_zero=True)),
]

PositiveMoney = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=False, allow_zero=False)),
]

PositivePrice = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=False, allow_zero=False)),
]

PositiveQuantity = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=False, allow_zero=False)),
]

PositiveRatio = Annotated[
    Decimal,
    BeforeValidator(lambda v: _parse_decimal(v, allow_negative=False, allow_zero=False)),
]

OptionalPositiveRatio = Annotated[
    Decimal | None,
    BeforeValidator(lambda v: _parse_optional_decimal(v, allow_negative=False, allow_zero=False)),
]

PercentageDecimal = Annotated[
    Decimal,
    BeforeValidator(
        lambda v: _parse_decimal(v, allow_negative=False, allow_zero=True, max_value=Decimal("100"))
    ),
]

OptionalNonNegativePercentage = Annotated[
    Decimal | None,
    BeforeValidator(lambda v: _parse_optional_decimal(v, allow_negative=False, allow_zero=True)),
]

PositiveOrderShares = Annotated[
    int,
    BeforeValidator(_parse_positive_order_shares),
]
