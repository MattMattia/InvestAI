"""
Pure Layer 1 session-aware TTL policies for market data connectors and caches (L-08, T-2.1.3).

Framework-agnostic: standard library and session_manager only.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.domain.services.session_manager import SessionInfo, SessionState

FAILED_DOWNLOAD_RETRY_SECONDS: float = 45.0

QUOTE_TTL_BY_STATE: dict[SessionState, float] = {
    SessionState.CORE: 45.0,
    SessionState.CONTINUOUS_24X7: 45.0,
    SessionState.PRE_MARKET: 60.0,
    SessionState.POST_MARKET: 60.0,
    SessionState.OVERNIGHT: 120.0,
    SessionState.MAINTENANCE: 300.0,
    SessionState.CLOSED: 300.0,
}

QUOTE_CACHE_TTL_BY_STATE: dict[SessionState, float] = {
    SessionState.CORE: 30.0,
    SessionState.CONTINUOUS_24X7: 30.0,
    SessionState.PRE_MARKET: 60.0,
    SessionState.POST_MARKET: 60.0,
    SessionState.OVERNIGHT: 120.0,
    SessionState.MAINTENANCE: 300.0,
    SessionState.CLOSED: 300.0,
}

INTRADAY_1D_TTL_BY_STATE: dict[SessionState, float] = {
    SessionState.CORE: 20.0,
    SessionState.CONTINUOUS_24X7: 20.0,
    SessionState.PRE_MARKET: 60.0,
    SessionState.POST_MARKET: 60.0,
    SessionState.OVERNIGHT: 120.0,
    SessionState.MAINTENANCE: 300.0,
    SessionState.CLOSED: 300.0,
}


def quote_ttl_for_state(state: SessionState) -> float:
    """Return provider quote and FX refresh TTL in seconds for the given session state."""
    return QUOTE_TTL_BY_STATE[state]


def quote_cache_ttl_for_state(state: SessionState) -> float:
    """Return InMemoryQuoteCache TTL in seconds for the given session state."""
    return QUOTE_CACHE_TTL_BY_STATE[state]


def intraday_1d_ttl_for_state(state: SessionState) -> float:
    """Return 1D intraday bar cache TTL in seconds for the given session state."""
    return INTRADAY_1D_TTL_BY_STATE[state]


def effective_retry_wait(state: SessionState, ok: bool) -> float:
    """Return seconds before next attempt: full state TTL if ok, capped at 45s on failure."""
    ttl = quote_ttl_for_state(state)
    return ttl if ok else min(ttl, FAILED_DOWNLOAD_RETRY_SECONDS)


def bounded_storage_ttl(state_ttl: float, session: SessionInfo, now: datetime) -> float:
    """
    Clamp a stored cache TTL so it never outlives the next session transition.

    Always returns at least 1.0 second. Requires a timezone-aware ``now``.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    ttl = float(state_ttl)
    if session.next_transition_at is None:
        return max(1.0, ttl)
    remaining = (session.next_transition_at - now.astimezone(UTC)).total_seconds()
    return max(1.0, min(ttl, remaining))
