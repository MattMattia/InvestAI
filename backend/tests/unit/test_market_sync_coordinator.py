"""
Leader lease and owner-fenced publication for the market sync (L-05, T-1.2.5, D2/D3).

Two coordinators share one fakeredis server, like two uvicorn workers share Redis. Only the
lease owner downloads, publishes and calls the sink; a lost lease discards the cycle.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from typing import Any

import fakeredis
import pytest
from app.domain.ports.market_state_store import MarketSnapshot, TickOutcome
from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator
from app.infrastructure.cache.redis_market_state import (
    LOCK_KEY,
    SNAPSHOT_KEY,
    InMemoryMarketStateStore,
    RedisMarketStateStore,
)

pytestmark = pytest.mark.unit


def make_snapshot(price: float = 100.0, generated_at: datetime | None = None) -> MarketSnapshot:
    moment = generated_at or datetime.now(UTC)
    return MarketSnapshot(
        generated_at=moment,
        last_external_sync_at=moment,
        real_prices={
            "GGAL": {
                "price": price,
                "previous_close": 95.0,
                "source": "YAHOO_LIVE",
                "observed_at": moment.isoformat(),
            }
        },
        quotes={
            "GGAL": {
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": price,
                "open_price": 96.0,
                "previous_close": 95.0,
            }
        },
        session_open={"GGAL": 96.0},
        fx=(1668.8, 1581.1),
        fx_last_update_at=moment,
        last_real_update_at=moment,
    )


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
async def make_store(
    server: fakeredis.FakeServer,
) -> AsyncGenerator[Callable[..., RedisMarketStateStore], None]:
    clients: list[Any] = []

    def _make(**kwargs: Any) -> RedisMarketStateStore:
        client = fakeredis.FakeAsyncRedis(server=server)
        clients.append(client)
        return RedisMarketStateStore(client, **kwargs)

    yield _make
    for client in clients:
        await client.aclose()


class SpySink:
    def __init__(self) -> None:
        self.calls: list[dict[str, dict[str, Any]]] = []

    async def __call__(self, real_prices: dict[str, dict[str, Any]]) -> int:
        self.calls.append(real_prices)
        return len(real_prices)


async def _noop() -> None:
    return None


class TestLease:
    async def test_owner_renews_and_a_second_token_cannot_steal(self, make_store) -> None:
        first = MarketSyncCoordinator(make_store(lease_ms=1_000), token="worker-a")
        second = MarketSyncCoordinator(make_store(lease_ms=1_000), token="worker-b")

        assert await first.try_lead() is True
        await asyncio.sleep(0.6)
        assert await first.try_lead() is True  # renewal pushes the expiry forward
        await asyncio.sleep(0.6)
        assert await second.try_lead() is False
        assert await first.try_lead() is True

    async def test_follower_takes_over_when_the_lease_expires(self, make_store) -> None:
        first = MarketSyncCoordinator(make_store(lease_ms=100), token="worker-a")
        second = MarketSyncCoordinator(make_store(lease_ms=100), token="worker-b")

        assert await first.try_lead() is True
        assert await second.try_lead() is False
        await asyncio.sleep(0.2)
        assert await second.try_lead() is True
        assert await first.try_lead() is False

    async def test_tokens_are_unique_per_coordinator(self, make_store) -> None:
        store = make_store()
        assert MarketSyncCoordinator(store).token != MarketSyncCoordinator(store).token

    async def test_release_never_deletes_a_lock_owned_by_someone_else(
        self, make_store, server: fakeredis.FakeServer
    ) -> None:
        first = MarketSyncCoordinator(make_store(lease_ms=100), token="worker-a")
        second = MarketSyncCoordinator(make_store(lease_ms=1_000), token="worker-b")
        assert await first.try_lead() is True
        await asyncio.sleep(0.2)
        assert await second.try_lead() is True

        await first.release()

        raw = fakeredis.FakeRedis(server=server)
        assert raw.get(LOCK_KEY) == b"worker-b"

    async def test_release_deletes_the_own_lock(
        self, make_store, server: fakeredis.FakeServer
    ) -> None:
        leader = MarketSyncCoordinator(make_store(), token="worker-a")
        assert await leader.try_lead() is True
        await leader.release()
        assert fakeredis.FakeRedis(server=server).get(LOCK_KEY) is None

    async def test_redis_error_counts_as_not_leader(
        self, make_store, server: fakeredis.FakeServer
    ) -> None:
        coordinator = MarketSyncCoordinator(make_store(), token="worker-a")
        server.connected = False
        assert await coordinator.try_lead() is False

    async def test_redis_outage_mid_term_demotes_the_leader(
        self, make_store, server: fakeredis.FakeServer
    ) -> None:
        coordinator = MarketSyncCoordinator(make_store(), token="worker-a")
        fetched: list[int] = []

        async def fetch() -> MarketSnapshot:
            fetched.append(1)
            return make_snapshot()

        assert await coordinator.run_tick(fetch=fetch, sink=None, on_follow=_noop) is (
            TickOutcome.LEADER
        )
        server.connected = False
        outcome = await coordinator.run_tick(fetch=fetch, sink=None, on_follow=_noop)
        assert outcome is TickOutcome.FOLLOWER
        assert fetched == [1]
        assert coordinator.is_leader is False


class TestPublication:
    async def test_publish_if_owner_fails_after_losing_the_lease(self, make_store) -> None:
        first = MarketSyncCoordinator(make_store(lease_ms=100), token="worker-a")
        second = MarketSyncCoordinator(make_store(lease_ms=1_000), token="worker-b")
        assert await first.try_lead() is True
        await asyncio.sleep(0.2)
        assert await second.try_lead() is True

        assert await first.publish_if_owner(make_snapshot(price=1.0)) is False
        assert await second.publish_if_owner(make_snapshot(price=2.0)) is True
        stored = await make_store().load_snapshot()
        assert stored is not None
        assert stored.real_prices["GGAL"]["price"] == 2.0

    async def test_lost_lease_during_fetch_discards_cycle_and_skips_sink(self, make_store) -> None:
        first = MarketSyncCoordinator(make_store(lease_ms=100), token="worker-a")
        second = MarketSyncCoordinator(make_store(lease_ms=1_000), token="worker-b")
        sink = SpySink()

        async def slow_fetch() -> MarketSnapshot:
            # The leader hangs past its lease and another worker takes over meanwhile.
            await asyncio.sleep(0.2)
            assert await second.try_lead() is True
            return make_snapshot(price=1.0)

        outcome = await first.run_tick(fetch=slow_fetch, sink=sink, on_follow=_noop)

        assert outcome is TickOutcome.LOST_LEASE
        assert sink.calls == []
        assert await make_store().load_snapshot() is None

    async def test_leader_publishes_then_calls_sink_with_real_prices(self, make_store) -> None:
        leader = MarketSyncCoordinator(make_store(), token="worker-a")
        sink = SpySink()
        snapshot = make_snapshot(price=123.45)

        async def fetch() -> MarketSnapshot:
            return snapshot

        outcome = await leader.run_tick(fetch=fetch, sink=sink, on_follow=_noop)

        assert outcome is TickOutcome.LEADER
        assert sink.calls == [snapshot.real_prices]
        assert await make_store().load_snapshot() == snapshot

    async def test_fetch_is_bounded_and_a_timeout_publishes_nothing(self, make_store) -> None:
        leader = MarketSyncCoordinator(make_store(), token="worker-a", fetch_timeout_s=0.05)
        sink = SpySink()

        async def hung_fetch() -> MarketSnapshot:
            await asyncio.sleep(5)
            return make_snapshot()

        outcome = await leader.run_tick(fetch=hung_fetch, sink=sink, on_follow=_noop)

        assert outcome is TickOutcome.FETCH_FAILED
        assert sink.calls == []
        assert await make_store().load_snapshot() is None

    async def test_sink_failure_does_not_break_the_tick(self, make_store) -> None:
        leader = MarketSyncCoordinator(make_store(), token="worker-a", sink_timeout_s=0.05)

        async def fetch() -> MarketSnapshot:
            return make_snapshot()

        async def stalled_sink(_prices: dict[str, dict[str, Any]]) -> None:
            await asyncio.sleep(5)

        async def broken_sink(_prices: dict[str, dict[str, Any]]) -> None:
            raise RuntimeError("database down")

        for sink in (stalled_sink, broken_sink):
            assert await leader.run_tick(fetch=fetch, sink=sink, on_follow=_noop) is (
                TickOutcome.LEADER
            )


class TestFollower:
    async def test_follower_refreshes_local_copy_and_never_fetches(self, make_store) -> None:
        leader = MarketSyncCoordinator(make_store(), token="worker-a")
        follower = MarketSyncCoordinator(make_store(), token="worker-b")
        fetched: list[str] = []
        followed: list[str] = []

        async def fetch() -> MarketSnapshot:
            fetched.append("b")
            return make_snapshot()

        async def on_follow() -> None:
            followed.append("b")

        assert await leader.try_lead() is True
        outcome = await follower.run_tick(fetch=fetch, sink=SpySink(), on_follow=on_follow)

        assert outcome is TickOutcome.FOLLOWER
        assert fetched == []
        assert followed == ["b"]

    async def test_new_leader_adopts_shared_state_before_its_first_fetch(self, make_store) -> None:
        coordinator = MarketSyncCoordinator(make_store(), token="worker-a")
        events: list[str] = []

        async def on_follow() -> None:
            events.append("adopt")

        async def fetch() -> MarketSnapshot:
            events.append("fetch")
            return make_snapshot()

        await coordinator.run_tick(fetch=fetch, sink=None, on_follow=on_follow)
        await coordinator.run_tick(fetch=fetch, sink=None, on_follow=on_follow)

        assert events == ["adopt", "fetch", "fetch"]


class TestRefreshRequest:
    async def test_refresh_request_is_consumed_once(self, make_store) -> None:
        store = make_store()
        assert await store.consume_refresh() is False
        await store.request_refresh()
        await store.request_refresh()
        assert await store.consume_refresh() is True
        assert await store.consume_refresh() is False


class TestBarsSingleFlight:
    async def test_only_one_worker_wins_the_bars_flight(self, make_store) -> None:
        first, second = make_store(), make_store()
        assert await first.try_bars_flight("XYZ", "1M") is True
        assert await second.try_bars_flight("XYZ", "1M") is False
        assert await second.try_bars_flight("XYZ", "1D") is True


class TestInMemoryStore:
    async def test_in_memory_lock_is_always_granted(self) -> None:
        store = InMemoryMarketStateStore()
        assert store.shared is False
        assert await store.try_lead("a") is True
        assert await store.try_lead("b") is True
        assert await store.publish_if_owner("b", make_snapshot()) is True
        assert await store.load_snapshot() is not None


async def test_snapshot_key_is_the_single_shared_document(
    make_store, server: fakeredis.FakeServer
) -> None:
    leader = MarketSyncCoordinator(make_store(), token="worker-a")
    assert await leader.try_lead() is True
    assert await leader.publish_if_owner(make_snapshot()) is True
    raw = fakeredis.FakeRedis(server=server)
    assert raw.exists(SNAPSHOT_KEY) == 1
    assert 0 < raw.ttl(SNAPSHOT_KEY) <= 86_400
