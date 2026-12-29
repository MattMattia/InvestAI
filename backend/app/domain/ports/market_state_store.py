"""
Port for the market state shared by every uvicorn worker (L-05, T-1.2.5).

The leader publishes one immutable snapshot per cycle; every worker keeps a local copy (L1)
and reads it synchronously. Pure types only: no Redis, FastAPI or SQLAlchemy imports here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class RealBarInput:
    """One real OHLCV bar queued by the leader for time-series persistence."""

    ticker: str
    timeframe: str
    timestamp: datetime | str
    open: Any
    high: Any
    low: Any
    close: Any
    volume: Any
    data_source: str = "YAHOO_LIVE"
    vwap: Any = None
    session_type: str | None = None
    currency: str | None = None
    market: str | None = None
    asset_type: str | None = None
    yahoo_symbol: str | None = None
    has_filled_values: bool = False


# Receives the real prices of a published snapshot (mark-to-market persistence).
RealPricesSink = Callable[[dict[str, dict[str, Any]]], Awaitable[object]]
# Receives closed real OHLCV bars from the leader after a published tick.
RealBarsSink = Callable[[Sequence[RealBarInput | Mapping[str, Any]]], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """
    One full market sync cycle, written with a single SET and read with a single GET.

    ``real_prices`` keeps the shape of ``PublicMarket10YProvider._REAL_PRICES`` (floats rounded
    to 2 decimals, ISO-8601 ``observed_at`` with zone). ``quotes`` carries only the real fields
    of the live state; simulated micro-ticks never enter a snapshot.
    """

    generated_at: datetime
    last_external_sync_at: datetime | None
    real_prices: Mapping[str, Mapping[str, Any]]
    quotes: Mapping[str, Mapping[str, Any]]
    session_open: Mapping[str, float]
    fx: tuple[float, float]
    fx_last_update_at: datetime | None
    last_real_update_at: datetime | None
    us_prices: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BarsEntry:
    """A real OHLCV series and the moment it was downloaded."""

    fetched_at: datetime
    bars: list[dict[str, Any]]


class TickOutcome(StrEnum):
    LEADER = "leader"
    FOLLOWER = "follower"
    LOST_LEASE = "lost_lease"
    FETCH_FAILED = "fetch_failed"


@runtime_checkable
class MarketStateStore(Protocol):
    """
    Shared market state. ``shared`` is False for the single-process in-memory store: that
    process is the only source, so it downloads on demand and never refreshes an L1 copy.
    Adapters never raise on backend errors: reads miss, writes report False.
    """

    @property
    def shared(self) -> bool: ...

    async def load_snapshot(self) -> MarketSnapshot | None: ...

    async def try_lead(self, token: str) -> bool: ...

    async def publish_if_owner(self, token: str, snapshot: MarketSnapshot) -> bool: ...

    async def release(self, token: str) -> bool: ...

    async def get_bars(self, ticker: str, timeframe: str) -> BarsEntry | None: ...

    async def set_bars(
        self, ticker: str, timeframe: str, entry: BarsEntry, ttl_seconds: float
    ) -> None: ...

    async def try_bars_flight(self, ticker: str, timeframe: str) -> bool: ...

    async def is_bars_failed(self, ticker: str, timeframe: str) -> bool: ...

    async def mark_bars_failed(self, ticker: str, timeframe: str, ttl_seconds: float) -> None: ...

    async def request_refresh(self) -> None: ...

    async def consume_refresh(self) -> bool: ...


@runtime_checkable
class MarketSyncCoordinatorPort(Protocol):
    """One sync tick: lead and publish, or follow the shared snapshot."""

    @property
    def is_leader(self) -> bool: ...

    async def run_tick(
        self,
        *,
        fetch: Callable[[], Awaitable[MarketSnapshot]],
        sink: RealPricesSink | None,
        on_follow: Callable[[], Awaitable[None]],
    ) -> TickOutcome: ...

    async def release(self) -> None: ...
