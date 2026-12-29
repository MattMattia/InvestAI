"""
Frame contract of ``/ws/market`` (L-06, T-1.2.7).

Server to client: ``{"v": 1, "type": ..., "ts": "<UTC ISO-8601>", "data": {...}}``. Market
numbers travel as JSON numbers (ADR-0008 D5) and every timestamp is UTC ISO-8601. Error frames
carry only a code: never internal detail nor an echo of what the client sent.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services.market_data_provider import PublicMarket10YProvider

logger = logging.getLogger("investai.ws")

PROTOCOL_VERSION = 1


class FrameType(StrEnum):
    AUTH_OK = "auth.ok"
    SNAPSHOT = "market.snapshot"
    PING = "ping"
    ERROR = "error"


class WsErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"  # noqa: S105 - an error code, not a credential
    AUTH_FAILED = "AUTH_FAILED"
    FORBIDDEN_ORIGIN = "FORBIDDEN_ORIGIN"
    TOO_MANY_CONNECTIONS = "TOO_MANY_CONNECTIONS"
    MESSAGE_TOO_LARGE = "MESSAGE_TOO_LARGE"
    INVALID_MESSAGE = "INVALID_MESSAGE"
    RATE_LIMITED = "RATE_LIMITED"
    SLOW_CONSUMER = "SLOW_CONSUMER"


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _utc_iso(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def encode_frame(frame_type: FrameType, data: dict[str, Any]) -> str:
    return json.dumps(
        {
            "v": PROTOCOL_VERSION,
            "type": frame_type.value,
            "ts": _utc_iso(datetime.now(UTC)),
            "data": data,
        },
        separators=(",", ":"),
        allow_nan=False,
        default=_json_default,
    )


def snapshot_frame(
    snapshot: MarketSnapshot,
    freshness: dict[str, Any],
    *,
    cedear_gaps: dict[str, dict[str, Any]] | None = None,
    sessions: dict[str, dict[str, Any]] | None = None,
) -> str:
    ccl, mep = snapshot.fx
    effective_sessions = (
        sessions if sessions is not None else PublicMarket10YProvider.sessions_payload()
    )
    payload: dict[str, Any] = {
        "generated_at": _utc_iso(snapshot.generated_at),
        "real_prices": {ticker: dict(e) for ticker, e in snapshot.real_prices.items()},
        "quotes": {ticker: dict(q) for ticker, q in snapshot.quotes.items()},
        "fx": {"ccl": ccl, "mep": mep},
        "freshness": freshness,
        "sessions": effective_sessions,
    }
    if cedear_gaps is not None:
        payload["cedear_gaps"] = cedear_gaps
    else:
        try:
            payload["cedear_gaps"] = PublicMarket10YProvider.compute_cedear_gaps_for_snapshot(
                snapshot
            )
        except Exception:
            logger.exception("ws_snapshot_cedear_gaps_failed")
    return encode_frame(FrameType.SNAPSHOT, payload)


def auth_ok_frame(exp: datetime) -> str:
    return encode_frame(FrameType.AUTH_OK, {"exp": _utc_iso(exp)})


def ping_frame() -> str:
    return encode_frame(FrameType.PING, {})


def error_frame(code: WsErrorCode) -> str:
    return encode_frame(FrameType.ERROR, {"code": code.value})
