"""
Typed JSON codec for the shared market state (L-05, T-1.2.5). Never pickle.

Envelope: ``{"v": 1, "kind": "<market_snapshot|bars>", "data": {...}}``.

- ``Decimal`` -> ``{"$dec": "<str>"}``; NaN, sNaN and Infinity are rejected (ADR-0008).
- ``datetime`` -> ``{"$dt": "<iso>"}``; it must carry a zone, is normalized to UTC, and a naive
  value is rejected on decode.
- ``float`` travels as a JSON number: Python's ``repr`` rebuilds the exact same value. Floats are
  never turned into Decimal; ``MarketPriceSync`` still quantizes when it persists.

Readers call ``decode_snapshot`` / ``decode_bars``: an unknown version, a wrong kind, corrupt
JSON or a failed validation is a cache miss (``None``), never an exception.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.domain.ports.market_state_store import BarsEntry, MarketSnapshot

logger = logging.getLogger("investai.market_state.codec")

SCHEMA_VERSION = 1
KIND_SNAPSHOT = "market_snapshot"
KIND_BARS = "bars"

_DEC_TAG = "$dec"
_DT_TAG = "$dt"


class CodecError(ValueError):
    """A value cannot be encoded, or a stored document is not a valid envelope."""


# ---------------------------------------------------------------------------
# Generic value encoding
# ---------------------------------------------------------------------------


def _to_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise CodecError("naive datetime")
    return moment.astimezone(UTC)


def _encode_tree(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CodecError("non-finite float")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise CodecError("non-finite Decimal")
        return {_DEC_TAG: str(value)}
    if isinstance(value, datetime):
        return {_DT_TAG: _to_utc(value).isoformat()}
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise CodecError("mapping keys must be strings")
        return {key: _encode_tree(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_encode_tree(item) for item in value]
    raise CodecError(f"unsupported type {type(value).__name__}")


def _decode_tagged(obj: dict[str, Any]) -> Any:
    if len(obj) != 1:
        return obj
    if _DEC_TAG in obj:
        raw = obj[_DEC_TAG]
        if not isinstance(raw, str):
            raise CodecError("Decimal tag must hold a string")
        try:
            value = Decimal(raw)
        except ArithmeticError as exc:
            raise CodecError("invalid Decimal") from exc
        if not value.is_finite():
            raise CodecError("non-finite Decimal")
        return value
    if _DT_TAG in obj:
        raw = obj[_DT_TAG]
        if not isinstance(raw, str):
            raise CodecError("datetime tag must hold a string")
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise CodecError("invalid datetime") from exc
        return _to_utc(moment)
    return obj


def _reject_constant(name: str) -> Any:
    raise CodecError(f"non-finite JSON constant {name}")


def encode_value(value: Any) -> str:
    """Encode a JSON tree with tagged Decimal/datetime; raises CodecError on invalid input."""
    try:
        return json.dumps(_encode_tree(value), allow_nan=False, separators=(",", ":"))
    except ValueError as exc:
        if isinstance(exc, CodecError):
            raise
        raise CodecError(str(exc)) from exc


def decode_value(raw: str | bytes) -> Any:
    """Decode what ``encode_value`` wrote; raises CodecError on anything else."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return json.loads(text, object_hook=_decode_tagged, parse_constant=_reject_constant)
    except CodecError:
        raise
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise CodecError("corrupt JSON") from exc


# ---------------------------------------------------------------------------
# Field validation
# ---------------------------------------------------------------------------


def _require(data: Mapping[str, Any], key: str) -> Any:
    if key not in data:
        raise CodecError(f"missing field {key}")
    return data[key]


def _mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CodecError(f"{field} must be an object")
    return value


def _number(value: Any, field: str, *, positive: bool = False) -> float:
    # bool is an int subclass: True must never pass as a price.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CodecError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0):
        raise CodecError(f"{field} is out of range")
    return number


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise CodecError(f"{field} must be a string")
    return value


def _optional_datetime(value: Any, field: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise CodecError(f"{field} must be a datetime")
    return value


def _aware_iso(value: Any, field: str) -> str:
    text = _text(value, field)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise CodecError(f"{field} is not ISO-8601") from exc
    if moment.tzinfo is None:
        raise CodecError(f"{field} has no zone")
    return text


def _optional_aware_iso(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _aware_iso(value, field)


def _optional_iso_date(value: Any, field: str) -> str | None:
    if value is None:
        return None
    text = _text(value, field)
    if len(text) != 10:
        raise CodecError(f"{field} is not YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise CodecError(f"{field} is not YYYY-MM-DD") from exc
    if parsed.isoformat() != text:
        raise CodecError(f"{field} is not YYYY-MM-DD")
    return text


_VALID_US_PRICE_SESSIONS = frozenset({"PRE_MARKET", "CORE", "POST_MARKET"})


def _real_price(ticker: str, entry: Any) -> dict[str, Any]:
    entry = _mapping(entry, f"real_prices.{ticker}")
    result: dict[str, Any] = {
        "price": _number(_require(entry, "price"), "price", positive=True),
        "previous_close": _number(_require(entry, "previous_close"), "previous_close"),
        "source": _text(_require(entry, "source"), "source"),
        "observed_at": _aware_iso(_require(entry, "observed_at"), "observed_at"),
    }
    if "market_time" in entry:
        result["market_time"] = _optional_aware_iso(entry["market_time"], "market_time")
    if "session_date" in entry:
        result["session_date"] = _optional_iso_date(entry["session_date"], "session_date")
    return result


def _us_price(symbol: str, entry: Any) -> dict[str, Any]:
    entry = _mapping(entry, f"us_prices.{symbol}")
    result: dict[str, Any] = {
        "price": _number(_require(entry, "price"), "price", positive=True),
        "market_time": _aware_iso(_require(entry, "market_time"), "market_time"),
        "observed_at": _aware_iso(_require(entry, "observed_at"), "observed_at"),
        "source": _text(_require(entry, "source"), "source"),
    }
    if "session" in entry:
        session_val = _text(entry["session"], "session")
        if session_val not in _VALID_US_PRICE_SESSIONS:
            raise CodecError(f"invalid us_prices session {session_val!r}")
        result["session"] = session_val
    return result


_QUOTE_TEXT_FIELDS = ("name", "asset_type", "currency")
_QUOTE_PRICE_FIELDS = ("base_price", "open_price", "previous_close")


def _quote(ticker: str, entry: Any) -> dict[str, Any]:
    entry = _mapping(entry, f"quotes.{ticker}")
    quote: dict[str, Any] = {f: _text(_require(entry, f), f) for f in _QUOTE_TEXT_FIELDS}
    quote.update({f: _number(_require(entry, f), f) for f in _QUOTE_PRICE_FIELDS})
    for field in ("high_price", "low_price"):
        if field in entry and entry[field] is not None:
            quote[field] = _number(entry[field], field, positive=True)
    if "volume_shares" in entry and entry["volume_shares"] is not None:
        vol = _number(entry["volume_shares"], "volume_shares")
        if vol < 0:
            raise CodecError("volume_shares must be non-negative")
        quote["volume_shares"] = int(vol)
    return quote


def _snapshot_from(data: Any) -> MarketSnapshot:
    data = _mapping(data, "data")
    generated_at = _optional_datetime(_require(data, "generated_at"), "generated_at")
    if generated_at is None:
        raise CodecError("generated_at is required")
    fx = _mapping(_require(data, "fx"), "fx")
    us_prices: dict[str, dict[str, Any]] = {}
    raw_us_prices = data.get("us_prices")
    if isinstance(raw_us_prices, Mapping):
        for sym, raw_entry in raw_us_prices.items():
            if not isinstance(sym, str) or not sym.strip():
                continue
            try:
                us_prices[sym] = _us_price(sym, raw_entry)
            except CodecError:
                logger.warning("market_state_us_price_entry_dropped symbol=%s", sym)
                continue
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=_optional_datetime(
            _require(data, "last_external_sync_at"), "last_external_sync_at"
        ),
        real_prices={
            _text(t, "ticker"): _real_price(t, e)
            for t, e in _mapping(_require(data, "real_prices"), "real_prices").items()
        },
        quotes={
            _text(t, "ticker"): _quote(t, e)
            for t, e in _mapping(_require(data, "quotes"), "quotes").items()
        },
        session_open={
            _text(t, "ticker"): _number(v, "session_open", positive=True)
            for t, v in _mapping(_require(data, "session_open"), "session_open").items()
        },
        fx=(
            _number(_require(fx, "ccl"), "ccl", positive=True),
            _number(_require(fx, "mep"), "mep", positive=True),
        ),
        fx_last_update_at=_optional_datetime(
            _require(data, "fx_last_update_at"), "fx_last_update_at"
        ),
        last_real_update_at=_optional_datetime(
            _require(data, "last_real_update_at"), "last_real_update_at"
        ),
        us_prices=us_prices,
    )


def _bar(bar: Any) -> dict[str, Any]:
    bar = _mapping(bar, "bar")
    _text(_require(bar, "timestamp"), "timestamp")
    _number(_require(bar, "close"), "close")
    for field in ("open", "high", "low", "volume", "vwap"):
        if field in bar:
            _number(bar[field], field)
    if "is_market_open" in bar and not isinstance(bar["is_market_open"], bool):
        raise CodecError("is_market_open must be a boolean")
    return dict(bar)


def _bars_from(data: Any) -> BarsEntry:
    data = _mapping(data, "data")
    fetched_at = _optional_datetime(_require(data, "fetched_at"), "fetched_at")
    if fetched_at is None:
        raise CodecError("fetched_at is required")
    bars = _require(data, "bars")
    if not isinstance(bars, list):
        raise CodecError("bars must be a list")
    return BarsEntry(fetched_at=fetched_at, bars=[_bar(b) for b in bars])


# ---------------------------------------------------------------------------
# Envelopes
# ---------------------------------------------------------------------------


def _encode_envelope(kind: str, data: Mapping[str, Any]) -> str:
    return encode_value({"v": SCHEMA_VERSION, "kind": kind, "data": data})


def _open_envelope(raw: str | bytes, kind: str) -> Any:
    envelope = decode_value(raw)
    if not isinstance(envelope, dict):
        raise CodecError("envelope must be an object")
    if envelope.get("v") != SCHEMA_VERSION:
        raise CodecError(f"unknown schema version {envelope.get('v')!r}")
    if envelope.get("kind") != kind:
        raise CodecError(f"expected kind {kind}")
    return _require(envelope, "data")


def encode_snapshot(snapshot: MarketSnapshot) -> str:
    """Encode and validate a snapshot; raises CodecError if it could not be read back."""
    data = {
        "generated_at": snapshot.generated_at,
        "last_external_sync_at": snapshot.last_external_sync_at,
        "real_prices": snapshot.real_prices,
        "quotes": snapshot.quotes,
        "session_open": snapshot.session_open,
        "fx": {"ccl": snapshot.fx[0], "mep": snapshot.fx[1]},
        "fx_last_update_at": snapshot.fx_last_update_at,
        "last_real_update_at": snapshot.last_real_update_at,
        "us_prices": snapshot.us_prices,
    }
    raw = _encode_envelope(KIND_SNAPSHOT, data)
    # Validate on write too: a leader must never publish what every reader would drop.
    _snapshot_from(_open_envelope(raw, KIND_SNAPSHOT))
    return raw


def decode_snapshot(raw: str | bytes | None) -> MarketSnapshot | None:
    """The snapshot, or None (cache miss) for anything unreadable."""
    if raw is None:
        return None
    try:
        return _snapshot_from(_open_envelope(raw, KIND_SNAPSHOT))
    except CodecError:
        return None


def encode_bars(entry: BarsEntry) -> str:
    raw = _encode_envelope(KIND_BARS, {"fetched_at": entry.fetched_at, "bars": entry.bars})
    _bars_from(_open_envelope(raw, KIND_BARS))
    return raw


def decode_bars(raw: str | bytes | None) -> BarsEntry | None:
    if raw is None:
        return None
    try:
        return _bars_from(_open_envelope(raw, KIND_BARS))
    except CodecError:
        return None
