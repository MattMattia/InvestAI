"""
Provider behaviour with the shared Redis state (L-05, T-1.2.5, D1).

In ``redis`` mode no request path calls a quote, FX or prewarm-series provider: followers read
their local copy (L1) refreshed from the single snapshot, micro-ticks stay local, and a forced
refresh only leaves a request for the leader.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import httpx
import pytest
from app.domain.ports.market_state_store import BarsEntry, MarketSnapshot
from app.domain.services import market_data_provider as mdp
from app.domain.services.data_freshness import DataFreshness
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.infrastructure.cache import codec
from app.infrastructure.cache.redis_market_state import (
    MARKET_EVENTS_CHANNEL,
    REFRESH_KEY,
    SNAPSHOT_KEY,
    RedisMarketStateStore,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
# Captured before any fixture swaps httpx.AsyncClient for the guard.
REAL_ASYNC_CLIENT = httpx.AsyncClient


class ForbiddenHttp:
    """Any outbound HTTP client creation is recorded and fails the call."""

    def __init__(self) -> None:
        self.created = 0

    def factory(self, *_args: Any, **_kwargs: Any) -> Any:
        self.created += 1
        raise AssertionError("a follower must not call an external provider")


def _snapshot(price: float = 7000.0, generated_at: datetime = NOW) -> MarketSnapshot:
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=generated_at,
        real_prices={
            "GGAL": {
                "price": price,
                "previous_close": 6900.0,
                "source": "YAHOO_LIVE",
                "observed_at": generated_at.isoformat(),
            }
        },
        quotes={
            "GGAL": {
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": price,
                "open_price": 6950.0,
                "previous_close": 6900.0,
            }
        },
        session_open={"GGAL": 6950.0},
        fx=(1700.5, 1650.25),
        fx_last_update_at=generated_at,
        last_real_update_at=generated_at,
    )


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
async def store(server: fakeredis.FakeServer) -> AsyncGenerator[RedisMarketStateStore, None]:
    client = fakeredis.FakeAsyncRedis(server=server)
    yield RedisMarketStateStore(client)
    await client.aclose()


@pytest.fixture
def forbidden_http(monkeypatch: pytest.MonkeyPatch) -> ForbiddenHttp:
    guard = ForbiddenHttp()
    monkeypatch.setattr(mdp.httpx, "AsyncClient", guard.factory)
    return guard


@pytest.fixture
def follower(
    monkeypatch: pytest.MonkeyPatch, store: RedisMarketStateStore, forbidden_http: ForbiddenHttp
) -> RedisMarketStateStore:
    """Isolated provider state wired to the shared store, as one uvicorn worker."""
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_EXTERNAL_SYNC", 0.0)
    monkeypatch.setattr(Provider, "_FX_STATE", (1668.8, 1581.1))
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_FRESHNESS", None)
    monkeypatch.setattr(Provider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(Provider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: NOW + timedelta(seconds=10)))
    monkeypatch.setattr(Provider, "_semaphore", asyncio.Semaphore(8))
    monkeypatch.setattr(Provider, "_STATE_STORE", store)
    return store


async def _publish(store: RedisMarketStateStore, snapshot: MarketSnapshot) -> None:
    assert await store.try_lead("leader-token") is True
    assert await store.publish_if_owner("leader-token", snapshot) is True


class TestQuotesPath:
    async def test_cold_follower_serves_seed_as_stale_without_external_calls(
        self, follower: RedisMarketStateStore, forbidden_http: ForbiddenHttp
    ) -> None:
        batch = await Provider.fetch_live_quotes_batch()

        assert forbidden_http.created == 0
        assert batch["quotes"], "the seed fallback still serves a market view"
        assert batch["data_freshness"] == DataFreshness.STALE.value

    async def test_follower_serves_shared_real_prices_and_fx(
        self, follower: RedisMarketStateStore, forbidden_http: ForbiddenHttp
    ) -> None:
        await _publish(follower, _snapshot(price=7000.0))

        batch = await Provider.fetch_live_quotes_batch(["GGAL"])

        assert forbidden_http.created == 0
        quote = batch["GGAL"]
        assert quote["base_price"] == 7000.0
        assert quote["previous_close"] == 6900.0
        assert quote["open_price"] == 6950.0
        assert quote["last_price"] == 7000.0
        assert quote["volume_shares"] == 0
        assert (batch["ccl_rate"], batch["mep_rate"]) == (1700.5, 1650.25)
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7000.0
        assert batch["data_freshness"] == DataFreshness.LIVE.value

    async def test_micro_ticks_never_reach_the_shared_store(
        self, follower: RedisMarketStateStore, server: fakeredis.FakeServer
    ) -> None:
        await _publish(follower, _snapshot())
        raw = fakeredis.FakeRedis(server=server)
        before = raw.get(SNAPSHOT_KEY)

        for _ in range(5):
            await Provider.fetch_live_quotes_batch()

        assert raw.get(SNAPSHOT_KEY) == before
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7000.0

    async def test_forced_refresh_only_leaves_a_request_for_the_leader(
        self,
        follower: RedisMarketStateStore,
        forbidden_http: ForbiddenHttp,
        server: fakeredis.FakeServer,
    ) -> None:
        await _publish(follower, _snapshot())

        await Provider.fetch_live_quotes_batch(force_refresh=True)

        assert forbidden_http.created == 0
        raw = fakeredis.FakeRedis(server=server)
        assert raw.get(REFRESH_KEY) is not None
        assert 0 < raw.ttl(REFRESH_KEY) <= 45

    async def test_new_snapshot_overwrites_real_fields_but_keeps_ticks_local(
        self, follower: RedisMarketStateStore
    ) -> None:
        await _publish(follower, _snapshot(price=7000.0))
        await Provider.fetch_live_quotes_batch()

        await _publish(follower, _snapshot(price=7100.0, generated_at=NOW + timedelta(seconds=45)))
        await Provider.refresh_local_state()
        batch = await Provider.fetch_live_quotes_batch(["GGAL"])

        assert batch["GGAL"]["base_price"] == 7100.0
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7100.0
        assert batch["GGAL"]["last_price"] == 7100.0

    async def test_request_path_rereads_the_store_only_after_five_seconds(
        self, follower: RedisMarketStateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loads: list[int] = []
        original = follower.load_snapshot

        async def counting_load() -> MarketSnapshot | None:
            loads.append(1)
            return await original()

        monkeypatch.setattr(follower, "load_snapshot", counting_load)
        clock = {"now": 1000.0}
        monkeypatch.setattr(Provider, "_L1_MONOTONIC", staticmethod(lambda: clock["now"]))

        await Provider.fetch_live_quotes_batch()
        await Provider.fetch_live_quotes_batch()
        clock["now"] += 5.1
        await Provider.fetch_live_quotes_batch()

        assert len(loads) == 2

    async def test_redis_outage_keeps_serving_the_local_copy(
        self, follower: RedisMarketStateStore, server: fakeredis.FakeServer
    ) -> None:
        await _publish(follower, _snapshot(price=7000.0))
        await Provider.refresh_local_state()
        server.connected = False

        batch = await Provider.fetch_live_quotes_batch(["GGAL"], force_refresh=True)

        assert batch["GGAL"]["base_price"] == 7000.0


class TestLeaderFetch:
    async def test_leader_snapshot_carries_shared_window_and_real_prices(
        self, follower: RedisMarketStateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        downloads: list[bool] = []

        async def fake_download(force: bool, on_connector_attempt: Any = None) -> None:
            downloads.append(force)
            Provider._LIVE_STATE["GGAL"] = {
                "ticker": "GGAL",
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "last_price": 7200.0,
                "base_price": 7200.0,
                "open_price": 7150.0,
                "previous_close": 7000.0,
            }
            Provider._REAL_PRICES["GGAL"] = {
                "price": 7200.0,
                "previous_close": 7000.0,
                "source": "YAHOO_LIVE",
                "observed_at": NOW.isoformat(),
            }
            Provider._LAST_EXTERNAL_SYNC = NOW.timestamp()

        async def no_series(*_args: Any, **_kwargs: Any) -> int:
            return 0

        monkeypatch.setattr(Provider, "_download_quotes_if_due", fake_download)
        monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)

        await follower.request_refresh()
        snapshot = await Provider.run_leader_fetch()

        assert downloads == [True], "a pending refresh request forces the download once"
        assert snapshot.real_prices["GGAL"]["price"] == 7200.0
        assert snapshot.quotes["GGAL"]["open_price"] == 7150.0
        assert snapshot.last_external_sync_at == datetime.fromtimestamp(NOW.timestamp(), UTC)
        assert await follower.consume_refresh() is False

    async def test_new_leader_respects_the_shared_45s_window(
        self,
        follower: RedisMarketStateStore,
        forbidden_http: ForbiddenHttp,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Follower clock is NOW + 10 s; marks at NOW are inside the 45 s / 300 s TTLs.
        await _publish(follower, _snapshot(generated_at=NOW))

        async def no_series(*_args: Any, **_kwargs: Any) -> int:
            return 0

        monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)
        await Provider.refresh_local_state()
        snapshot = await Provider.run_leader_fetch()

        assert forbidden_http.created == 0, "the previous leader already downloaded this window"
        assert snapshot.real_prices["GGAL"]["price"] == 7000.0


class TestSeries:
    async def test_follower_reads_prewarm_series_from_the_store(
        self, follower: RedisMarketStateStore, forbidden_http: ForbiddenHttp
    ) -> None:
        bars = [
            {
                "timestamp": f"2026-11-{day:02d}T00:00:00+00:00",
                "open": 100.0 + day,
                "high": 101.0 + day,
                "low": 99.0 + day,
                "close": 100.5 + day,
                "volume": 1000,
                "vwap": 100.2 + day,
                "is_market_open": True,
            }
            for day in range(1, 11)
        ]
        await follower.set_bars("GGAL", "1M", BarsEntry(fetched_at=NOW, bars=bars), 600.0)

        result = await Provider.fetch_live_historical_bars("GGAL", "1M")

        assert forbidden_http.created == 0
        assert [b["open"] for b in result] == [b["open"] for b in bars]

    async def test_follower_never_downloads_a_missing_prewarm_series(
        self, follower: RedisMarketStateStore, forbidden_http: ForbiddenHttp
    ) -> None:
        result = await Provider.fetch_live_historical_bars("GGAL", "1M")

        assert forbidden_http.created == 0
        assert result == [], "no fabricated bars when prewarm series is missing (OBS-G1-05)"

    async def test_on_demand_series_loser_of_single_flight_does_not_download(
        self, follower: RedisMarketStateStore, forbidden_http: ForbiddenHttp
    ) -> None:
        assert "KO" not in Provider.PREWARM_TICKERS
        other_worker = await follower.try_bars_flight("KO", "1M")
        assert other_worker is True

        result = await Provider.fetch_live_historical_bars("KO", "1M")

        assert forbidden_http.created == 0
        assert result == []

    async def test_on_demand_series_winner_downloads_and_shares(
        self, follower: RedisMarketStateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars = [
            {
                "timestamp": f"2026-11-{day:02d}T00:00:00+00:00",
                "open": 50.0,
                "high": 51.0,
                "low": 49.0,
                "close": 50.5,
                "volume": 10,
                "vwap": 50.2,
                "is_market_open": True,
            }
            for day in range(1, 11)
        ]

        async def fake_download(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], list]:
            return {}, [dict(b) for b in bars]

        monkeypatch.setattr(mdp.httpx, "AsyncClient", REAL_ASYNC_CLIENT)
        monkeypatch.setattr(Provider, "_download_chart_bars", fake_download)

        await Provider.fetch_live_historical_bars("KO", "1M")

        shared = await follower.get_bars("KO", "1M")
        assert shared is not None
        assert [b["open"] for b in shared.bars] == [50.0] * 10


class TestPublishIfOwner:
    async def test_publish_reaches_the_channel_only_while_owning_the_lock(
        self, server: fakeredis.FakeServer
    ) -> None:
        client = fakeredis.FakeAsyncRedis(server=server)
        listener = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        pubsub = listener.pubsub()
        await pubsub.subscribe(MARKET_EVENTS_CHANNEL)
        await pubsub.get_message(timeout=1.0)

        assert await store.try_lead("owner") is True
        assert await store.publish_if_owner("intruder", _snapshot()) is False
        assert await pubsub.get_message(timeout=0.2) is None

        assert await store.publish_if_owner("owner", _snapshot()) is True
        message = await pubsub.get_message(timeout=1.0)
        assert message is not None
        assert message["data"] == await client.get(SNAPSHOT_KEY)
        assert codec.decode_snapshot(message["data"]) == _snapshot()

        await pubsub.aclose()
        await listener.aclose()
        await client.aclose()
