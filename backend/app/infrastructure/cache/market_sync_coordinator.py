"""
Leader election for the market sync between uvicorn workers (L-05, T-1.2.5, D2).

Each coordinator owns a token ``{hostname}:{pid}:{uuid4}``. One tick:

1. ``try_lead()`` renews the own lease or takes a free one. Not leader -> refresh L1, stop.
2. The download runs bounded by ``fetch_timeout_s`` (25 s < 45 s lease).
3. ``try_lead()`` again, then ``publish_if_owner()``: either fails -> the lease was lost, the
   cycle is discarded and the sink is NOT called.
4. The sink (``MarketPriceSync.persist``) runs bounded by ``sink_timeout_s``.

The lease is renewed only here, inside the loop, never by a side task: a hung leader stops
renewing and loses the lease. No class state, so two coordinators can run in one process.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Awaitable, Callable

from app.domain.ports.market_state_store import (
    MarketSnapshot,
    MarketStateStore,
    RealPricesSink,
    TickOutcome,
)

logger = logging.getLogger("investai.market_sync_coordinator")

CYCLE_FETCH_TIMEOUT_SECONDS = 25.0
SINK_TIMEOUT_SECONDS = 10.0


def new_leader_token() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"


class MarketSyncCoordinator:
    def __init__(
        self,
        store: MarketStateStore,
        *,
        token: str | None = None,
        fetch_timeout_s: float = CYCLE_FETCH_TIMEOUT_SECONDS,
        sink_timeout_s: float = SINK_TIMEOUT_SECONDS,
    ) -> None:
        self._store = store
        self._token = token or new_leader_token()
        self._fetch_timeout = fetch_timeout_s
        self._sink_timeout = sink_timeout_s
        self._is_leader = False

    @property
    def token(self) -> str:
        return self._token

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    async def try_lead(self) -> bool:
        return await self._store.try_lead(self._token)

    async def publish_if_owner(self, snapshot: MarketSnapshot) -> bool:
        return await self._store.publish_if_owner(self._token, snapshot)

    async def release(self) -> None:
        self._is_leader = False
        await self._store.release(self._token)

    def _demote(self, reason: str) -> None:
        if self._is_leader:
            logger.warning("market_sync_leadership_lost reason=%s", reason)
        self._is_leader = False

    async def run_tick(
        self,
        *,
        fetch: Callable[[], Awaitable[MarketSnapshot]],
        sink: RealPricesSink | None,
        on_follow: Callable[[], Awaitable[None]],
    ) -> TickOutcome:
        if not await self.try_lead():
            self._demote("lease_not_held")
            await on_follow()
            return TickOutcome.FOLLOWER

        if not self._is_leader:
            # A new leader first adopts the shared snapshot (its 45 s download window included).
            await on_follow()
            self._is_leader = True
            logger.info("market_sync_leadership_acquired token=%s", self._token)

        try:
            snapshot = await asyncio.wait_for(fetch(), timeout=self._fetch_timeout)
        except TimeoutError:
            logger.warning("market_sync_fetch_timeout timeout_s=%.1f", self._fetch_timeout)
            return TickOutcome.FETCH_FAILED
        except Exception as exc:
            logger.warning("market_sync_fetch_failed error=%s", type(exc).__name__)
            return TickOutcome.FETCH_FAILED

        if not await self.try_lead() or not await self.publish_if_owner(snapshot):
            self._demote("lease_lost_before_publish")
            return TickOutcome.LOST_LEASE

        if sink is not None and snapshot.real_prices:
            await self._run_sink(sink, snapshot)
        return TickOutcome.LEADER

    async def _run_sink(self, sink: RealPricesSink, snapshot: MarketSnapshot) -> None:
        prices = {ticker: dict(entry) for ticker, entry in snapshot.real_prices.items()}
        try:
            # Bounded: a locked database cannot stop the quote refresh.
            await asyncio.wait_for(sink(prices), timeout=self._sink_timeout)
        except TimeoutError:
            logger.warning("market_real_prices_sink_timeout timeout_s=%.1f", self._sink_timeout)
        except Exception as exc:
            logger.warning("market_real_prices_sink_failed error=%s", exc)
