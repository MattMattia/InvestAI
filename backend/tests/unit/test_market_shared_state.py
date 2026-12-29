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
    REFRESH_KEY,
    SNAPSHOT_KEY,
    RedisMarketStateStore,
    market_events_channel,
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
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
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
        await pubsub.subscribe(market_events_channel(client))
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


# ---------------------------------------------------------------------------------------------
# L-09 Tanda 3: v=1 compat, OBS-G1-16 (b/c), US price leader fetch, budget, isolation
# ---------------------------------------------------------------------------------------------


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class _RoutableHttp:
    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requested: list[str] = []

    def factory(self, *_args: Any, **_kwargs: Any) -> _RoutableHttp:
        return self

    async def __aenter__(self) -> _RoutableHttp:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def get(self, url: str, **_kwargs: Any) -> _FakeHttpResponse:
        self.requested.append(url)
        for fragment, handler in self.routes.items():
            if fragment in url:
                if callable(handler):
                    res = handler(url)
                    if asyncio.iscoroutine(res):
                        return await res
                    return res
                if isinstance(handler, Exception):
                    raise handler
                return handler
        raise httpx.ConnectTimeout(f"unmocked url: {url}")


def _us_5m_payload(points: list[tuple[datetime, float | None]]) -> dict[str, Any]:
    return {
        "chart": {
            "result": [
                {
                    "meta": {},
                    "timestamp": [int(ts.timestamp()) for ts, _ in points],
                    "indicators": {"quote": [{"close": [c for _, c in points]}]},
                }
            ]
        }
    }


def _isolated_leader(
    monkeypatch: pytest.MonkeyPatch,
    clock_ref: dict[str, datetime],
    *,
    store: RedisMarketStateStore | None = None,
    universe: list[dict[str, Any]] | None = None,
) -> tuple[_RoutableHttp, list[str]]:
    from app.infrastructure.market_data import ssrf_guard

    http = _RoutableHttp()
    ssrf_urls: list[str] = []

    def fake_ssrf(url: str, dns_resolver: Any = None) -> str:
        ssrf_urls.append(url)
        return url

    monkeypatch.setattr(mdp.httpx, "AsyncClient", http.factory)
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", fake_ssrf)
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_EXTERNAL_SYNC", 0.0)
    monkeypatch.setattr(Provider, "_FX_STATE", (1751.30, 1700.0))
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_FRESHNESS", None)
    monkeypatch.setattr(Provider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(Provider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: clock_ref["now"]))
    monkeypatch.setattr(Provider, "_semaphore", asyncio.Semaphore(8))
    monkeypatch.setattr(Provider, "_us_semaphore", asyncio.Semaphore(5))
    monkeypatch.setattr(Provider, "_STATE_STORE", store)
    if universe is not None:
        monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_CATALOG", universe)
        monkeypatch.setattr(
            mdp,
            "BYMA_CURATED_UNIVERSE_MAP",
            {item["ticker"]: dict(item) for item in universe},
        )
    return http, ssrf_urls


class TestL09SnapshotHighLowAndSessionDate:
    async def test_follower_adopts_volume_high_low_and_us_prices(
        self,
        follower: RedisMarketStateStore,
        forbidden_http: ForbiddenHttp,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(Provider, "_US_PRICES", {})
        snap = MarketSnapshot(
            generated_at=NOW,
            last_external_sync_at=NOW,
            real_prices={
                "AAPL": {
                    "price": 15120.0,
                    "previous_close": 15000.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": NOW.isoformat(),
                    "session_date": "2026-12-18",
                }
            },
            quotes={
                "AAPL": {
                    "name": "Apple Inc. (CEDEAR 20:1)",
                    "asset_type": "CEDEAR",
                    "currency": "ARS",
                    "base_price": 15120.0,
                    "open_price": 15050.0,
                    "previous_close": 15000.0,
                    "high_price": 15300.0,
                    "low_price": 14900.0,
                    "volume_shares": 520000,
                }
            },
            session_open={"AAPL": 15050.0},
            fx=(1751.30, 1700.0),
            fx_last_update_at=NOW,
            last_real_update_at=NOW,
            us_prices={
                "AAPL": {
                    "price": 230.0,
                    "market_time": NOW.isoformat(),
                    "observed_at": NOW.isoformat(),
                    "session": "CORE",
                    "source": "YAHOO_US_LIVE",
                }
            },
        )
        await _publish(follower, snap)

        batch = await Provider.fetch_live_quotes_batch(["AAPL"])

        assert forbidden_http.created == 0
        q = batch["AAPL"]
        assert q["volume_shares"] == 520000
        assert q["high_price"] == 15300.0
        assert q["low_price"] == 14900.0
        assert Provider._US_PRICES["AAPL"]["price"] == 230.0
        assert Provider._REAL_PRICES["AAPL"]["session_date"] == "2026-12-18"

    async def test_leader_yahoo_high_low_never_uses_5d_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Tuesday 15:00 UTC = 12:00 ART (BYMA CORE)
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        universe = [
            {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "NVDA.BA",
                "target_price": 10000.0,
            }
        ]
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        day_ts = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
        # 5 days of closes with huge historical spike 18000 / dip 8000, NO regularMarketDayHigh/Low
        http.routes["NVDA.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 12180.0},
                            "timestamp": [day_ts - 86400 * (4 - i) for i in range(5)],
                            "indicators": {
                                "quote": [
                                    {
                                        "open": [10000.0, 17500.0, 8200.0, 11000.0, 12270.0],
                                        "close": [10100.0, 18000.0, 8000.0, 11100.0, 12180.0],
                                    }
                                ]
                            },
                        }
                    ]
                }
            },
        )
        await Provider._download_quotes_if_due(force=True)
        q = Provider._LIVE_STATE["NVDA"]
        assert q["high_price"] == 12270.0
        assert q["low_price"] == 12180.0
        assert Provider._REAL_PRICES["NVDA"]["session_date"] == "2026-12-22"

        # When last bar carries intraday high/low (still without regularMarketDayHigh/Low),
        # use ONLY the last bar's high/low, never the 5-day extrema.
        http.routes["NVDA.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 12180.0},
                            "timestamp": [day_ts - 86400 * (4 - i) for i in range(5)],
                            "indicators": {
                                "quote": [
                                    {
                                        "open": [10000.0, 17500.0, 8200.0, 11000.0, 12270.0],
                                        "high": [10200.0, 19000.0, 8500.0, 11200.0, 12350.0],
                                        "low": [9900.0, 17000.0, 7500.0, 10900.0, 12100.0],
                                        "close": [10100.0, 18000.0, 8000.0, 11100.0, 12180.0],
                                    }
                                ]
                            },
                        }
                    ]
                }
            },
        )
        await Provider._download_quotes_if_due(force=True)
        q2 = Provider._LIVE_STATE["NVDA"]
        assert q2["high_price"] == 12350.0
        assert q2["low_price"] == 12100.0

    async def test_session_date_ignores_trailing_null_close_and_google_has_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 15000.0,
            },
            {
                "ticker": "KO",
                "name": "Coca-Cola",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "KO.BA",
                "target_price": 15000.0,
            },
        ]
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        ts_prev = int(datetime(2026, 12, 21, 13, 30, tzinfo=UTC).timestamp())
        ts_curr = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
        http.routes["AAPL.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 20000.0},
                            "timestamp": [ts_prev, ts_curr],
                            "indicators": {
                                "quote": [{"open": [19900.0, None], "close": [20000.0, None]}]
                            },
                        }
                    ]
                }
            },
        )
        http.routes["quote/KO:BCBA"] = _FakeHttpResponse(
            200, text='ko <div data-last-price="15340.0">'
        )
        await Provider._download_quotes_if_due(force=True)
        assert Provider._REAL_PRICES["AAPL"]["session_date"] == "2026-12-21"
        assert Provider._REAL_PRICES["KO"].get("session_date") is None


class TestL09BarsFailureBackoff:
    async def test_local_bars_backoff_45s_skips_http_and_retries_after_46s(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock)
        # Empty 200 counts as failure
        http.routes["AL30.BA"] = _FakeHttpResponse(200, {"chart": {"result": []}})

        bars0 = await Provider.fetch_live_historical_bars("AL30", "1M")
        assert bars0 == []
        calls_t0 = len([u for u in http.requested if "AL30.BA" in u and "range=1mo" in u])
        assert calls_t0 == 1

        # At t=10s: 0 HTTP calls
        http.requested.clear()
        clock["now"] += timedelta(seconds=10)
        bars10 = await Provider.fetch_live_historical_bars("AL30", "1M")
        assert bars10 == []
        assert [u for u in http.requested if "AL30.BA" in u and "range=1mo" in u] == []

        # At t=46s: retries Yahoo
        clock["now"] += timedelta(seconds=36)
        bars46 = await Provider.fetch_live_historical_bars("AL30", "1M")
        assert bars46 == []
        assert len([u for u in http.requested if "AL30.BA" in u and "range=1mo" in u]) == 1

    async def test_redis_bars_backoff_shared_and_local_fallback_when_redis_down(
        self, monkeypatch: pytest.MonkeyPatch, server: fakeredis.FakeServer
    ) -> None:
        from app.infrastructure.cache.redis_market_state import bars_fail_key

        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock, store=store)
        http.routes["AL30.BA"] = httpx.ConnectTimeout("timeout")

        try:
            assert await Provider.fetch_live_historical_bars("AL30", "1M", as_leader=True) == []
            key = bars_fail_key("AL30", "1M")
            assert key == "investai:market:bars_fail:AL30:1M"
            assert await store.is_bars_failed("AL30", "1M") is True
            ttl = await client.ttl(key)
            assert 0 < ttl <= 45

            # Another worker with empty local marks sees Redis fail mark -> 0 HTTP calls
            Provider._BARS_FAILURE_MARKS.clear()
            http.requested.clear()
            assert await Provider.fetch_live_historical_bars("AL30", "1M", as_leader=True) == []
            assert http.requested == []

            # Redis outage -> local mark still prevents HTTP calls
            await client.delete(key)
            assert await Provider.fetch_live_historical_bars("AL30", "1M", as_leader=True) == []
            assert len(http.requested) == 1
            http.requested.clear()
            server.connected = False
            clock["now"] += timedelta(seconds=10)
            assert await Provider.fetch_live_historical_bars("AL30", "1M", as_leader=True) == []
            assert http.requested == []
        finally:
            server.connected = True
            await client.aclose()


class TestL09UsPricesLeaderBudgetAndIsolation:
    async def test_us_download_skipped_in_byma_core_runs_after_close_with_ssrf_and_range_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        # 1. During BYMA CORE (Tue 15:00 UTC = 12:00 ART): zero US downloads
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        http, ssrf_urls = _isolated_leader(monkeypatch, clock, universe=universe)
        await Provider._download_quotes_if_due(force=True)
        assert not any("includePrePost=true" in u for u in http.requested)

        # 2. Outside BYMA CORE (Tue 22:00 UTC = 19:00 ART = 17:00 ET, US POST_MARKET):
        # Empty 1d response -> schedules range=5d for NEXT cycle, NOT same cycle
        clock["now"] = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
        http.requested.clear()
        ssrf_urls.clear()
        http.routes["chart/AAPL?range=1d&interval=5m&includePrePost=true"] = _FakeHttpResponse(
            200, _us_5m_payload([])
        )
        await Provider._download_quotes_if_due(force=False)
        us_calls = [u for u in http.requested if "includePrePost=true" in u]
        assert us_calls == [
            "https://query2.finance.yahoo.com/v8/finance/chart/AAPL?range=1d&interval=5m&includePrePost=true"
        ]
        assert us_calls[0] in ssrf_urls
        assert "AAPL" not in Provider._US_PRICES

        # Next cycle after 45s failure wait -> uses range=5d and discards OVERNIGHT point
        clock["now"] += timedelta(seconds=46)
        http.requested.clear()
        post_pt = datetime(2026, 12, 22, 21, 55, tzinfo=UTC)  # 16:55 ET -> POST_MARKET
        overnight_pt = datetime(2026, 12, 23, 1, 30, tzinfo=UTC)  # 20:30 ET -> OVERNIGHT (invalid)
        http.routes["chart/AAPL?range=5d&interval=5m&includePrePost=true"] = _FakeHttpResponse(
            200,
            _us_5m_payload([(post_pt, 230.25), (overnight_pt, 999.0)]),
        )
        await Provider._download_quotes_if_due(force=False)
        us_calls_2 = [u for u in http.requested if "includePrePost=true" in u]
        assert us_calls_2 == [
            "https://query2.finance.yahoo.com/v8/finance/chart/AAPL?range=5d&interval=5m&includePrePost=true"
        ]
        assert Provider._US_PRICES["AAPL"]["price"] == 230.25
        assert Provider._US_PRICES["AAPL"]["session"] == "POST_MARKET"
        assert Provider._US_PRICES["AAPL"]["market_time"] == post_pt.isoformat()

    async def test_early_return_runs_us_downloads_at_night_when_byma_and_fx_are_fresh(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        # Tue 22:00 UTC (19:00 ART BYMA CLOSED, 17:00 ET US POST_MARKET)
        clock = {"now": datetime(2026, 12, 22, 22, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        http.routes["dolarapi.com"] = _FakeHttpResponse(
            200, [{"casa": "contadoconliqui", "venta": 1750.0}, {"casa": "bolsa", "venta": 1700.0}]
        )
        day_ts = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
        http.routes["AAPL.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 20000.0},
                            "timestamp": [day_ts],
                            "indicators": {"quote": [{"open": [19900.0], "close": [20000.0]}]},
                        }
                    ]
                }
            },
        )
        pt1 = datetime(2026, 12, 22, 21, 55, tzinfo=UTC)
        http.routes["includePrePost=true"] = _FakeHttpResponse(200, _us_5m_payload([(pt1, 230.0)]))

        await Provider._download_quotes_if_due(force=False)
        assert Provider._US_PRICES["AAPL"]["price"] == 230.0

        # +61s: BYMA & FX have 300s CLOSED TTL (NOT due), US POST_MARKET has 60s TTL (DUE!)
        clock["now"] += timedelta(seconds=61)
        http.requested.clear()
        pt2 = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
        http.routes["includePrePost=true"] = _FakeHttpResponse(200, _us_5m_payload([(pt2, 231.5)]))

        await Provider._download_quotes_if_due(force=False)
        assert not any("dolarapi.com" in u or "AAPL.BA" in u for u in http.requested)
        assert any("includePrePost=true" in u for u in http.requested)
        assert Provider._US_PRICES["AAPL"]["price"] == 231.5

    async def test_follower_takeover_respects_us_marks_from_snapshot(
        self,
        follower: RedisMarketStateStore,
        forbidden_http: ForbiddenHttp,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Tue 22:00 UTC (BYMA CLOSED, US POST_MARKET 60s TTL)
        t_snap = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
        monkeypatch.setattr(
            Provider, "_CLOCK", staticmethod(lambda: t_snap + timedelta(seconds=15))
        )
        monkeypatch.setattr(Provider, "_US_PRICES", {})
        monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_CATALOG", universe)
        monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_MAP", {"AAPL": dict(universe[0])})

        snap = MarketSnapshot(
            generated_at=t_snap,
            last_external_sync_at=t_snap,
            real_prices={
                "AAPL": {
                    "price": 20000.0,
                    "previous_close": 19900.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": t_snap.isoformat(),
                    "session_date": "2026-12-22",
                }
            },
            quotes={
                "AAPL": {
                    "name": "Apple",
                    "asset_type": "CEDEAR",
                    "currency": "ARS",
                    "base_price": 20000.0,
                    "open_price": 19950.0,
                    "previous_close": 19900.0,
                }
            },
            session_open={"AAPL": 19950.0},
            fx=(1750.0, 1700.0),
            fx_last_update_at=t_snap,
            last_real_update_at=t_snap,
            us_prices={
                "AAPL": {
                    "price": 230.0,
                    "market_time": (t_snap - timedelta(minutes=5)).isoformat(),
                    "observed_at": t_snap.isoformat(),
                    "session": "POST_MARKET",
                    "source": "YAHOO_US_LIVE",
                }
            },
        )
        await _publish(follower, snap)

        async def no_series(*_args: Any, **_kwargs: Any) -> int:
            return 0

        monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)
        await Provider.refresh_local_state()
        assert "US:AAPL" in Provider._SYNC_MARKS
        result_snap = await Provider.run_leader_fetch()
        assert forbidden_http.created == 0
        assert result_snap.us_prices["AAPL"]["price"] == 230.0

    async def test_hanging_yahoo_us_respects_budget_cancels_tasks_and_keeps_prior_us_price(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        clock = {"now": datetime(2026, 12, 22, 22, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        monkeypatch.setattr(Provider, "US_FETCH_BUDGET_SECONDS", 0.05)

        prior_obs = datetime(2026, 12, 22, 21, 50, tzinfo=UTC).isoformat()
        Provider._US_PRICES["AAPL"] = {
            "price": 229.0,
            "market_time": datetime(2026, 12, 22, 21, 45, tzinfo=UTC).isoformat(),
            "observed_at": prior_obs,
            "session": "POST_MARKET",
            "source": "YAHOO_US_LIVE",
        }
        day_ts = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
        http.routes["AAPL.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 20000.0},
                            "timestamp": [day_ts],
                            "indicators": {"quote": [{"open": [19900.0], "close": [20000.0]}]},
                        }
                    ]
                }
            },
        )
        us_cancelled = asyncio.Event()

        async def hang_us(_url: str) -> _FakeHttpResponse:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                us_cancelled.set()
                raise
            return _FakeHttpResponse(500)

        http.routes["includePrePost=true"] = hang_us

        await asyncio.wait_for(Provider._download_quotes_if_due(force=True), timeout=2.0)

        assert us_cancelled.is_set(), "hanging US download must be cancelled at budget"
        current = asyncio.current_task()
        orphan_us_tasks = [
            t for t in asyncio.all_tasks() if t is not current and t.get_name().startswith("us-")
        ]
        assert orphan_us_tasks == []
        # BYMA quote still succeeded, and prior US price kept its original observed_at
        assert Provider._REAL_PRICES["AAPL"]["price"] == 20000.0
        assert Provider._US_PRICES["AAPL"]["price"] == 229.0
        assert Provider._US_PRICES["AAPL"]["observed_at"] == prior_obs

    async def test_failed_byma_branch_leaves_no_us_download_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        clock = {"now": datetime(2026, 12, 22, 22, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        point = datetime(2026, 12, 22, 21, 55, tzinfo=UTC)

        async def slow_us(_url: str) -> _FakeHttpResponse:
            await asyncio.sleep(0.02)
            return _FakeHttpResponse(200, _us_5m_payload([(point, 230.0)]))

        async def broken_fx(*_args: Any, **_kwargs: Any) -> tuple[float, float]:
            raise RuntimeError("unexpected fx failure")

        http.routes["includePrePost=true"] = slow_us
        monkeypatch.setattr(Provider, "fetch_live_fx_rates", broken_fx)

        await Provider._download_quotes_if_due(force=True)

        orphans = [t for t in asyncio.all_tasks() if t.get_name().startswith("us-quote-")]
        assert orphans == []
        assert Provider._US_PRICES["AAPL"]["price"] == 230.0

    def test_us_connector_has_its_own_metric_label(self) -> None:
        from app.core.metrics import KNOWN_MARKET_CONNECTORS

        assert "yahoo_us" in KNOWN_MARKET_CONNECTORS

    async def test_usd_price_never_contaminates_real_prices_live_state_or_last_real_update(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 20000.0,
            }
        ]
        byma_time = datetime(2026, 12, 22, 21, 30, tzinfo=UTC)
        clock = {"now": byma_time}
        http, _ = _isolated_leader(monkeypatch, clock, universe=universe)
        day_ts = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
        http.routes["AAPL.BA"] = _FakeHttpResponse(
            200,
            {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 20000.0},
                            "timestamp": [day_ts],
                            "indicators": {"quote": [{"open": [19900.0], "close": [20000.0]}]},
                        }
                    ]
                }
            },
        )
        http.routes["dolarapi.com"] = _FakeHttpResponse(
            200, [{"casa": "contadoconliqui", "venta": 1750.0}, {"casa": "bolsa", "venta": 1700.0}]
        )
        pt = datetime(2026, 12, 22, 21, 25, tzinfo=UTC)
        http.routes["includePrePost=true"] = _FakeHttpResponse(200, _us_5m_payload([(pt, 230.0)]))

        await Provider._download_quotes_if_due(force=True)
        assert Provider._LAST_REAL_UPDATE_AT == byma_time

        # Advance 65s so only US runs -> _LAST_REAL_UPDATE_AT and BYMA price MUST NOT change
        clock["now"] = byma_time + timedelta(seconds=65)
        pt2 = datetime(2026, 12, 22, 21, 30, tzinfo=UTC)
        http.routes["includePrePost=true"] = _FakeHttpResponse(200, _us_5m_payload([(pt2, 235.0)]))
        await Provider._download_quotes_if_due(force=False)

        snap = Provider.build_snapshot()
        assert Provider._US_PRICES["AAPL"]["price"] == 235.0
        assert Provider._REAL_PRICES["AAPL"]["price"] == 20000.0
        assert Provider._LIVE_STATE["AAPL"]["base_price"] == 20000.0
        assert Provider._LIVE_STATE["AAPL"]["last_price"] == 20000.0
        assert snap.real_prices["AAPL"]["price"] == 20000.0
        assert snap.us_prices["AAPL"]["price"] == 235.0
        assert Provider._LAST_REAL_UPDATE_AT == byma_time

    def test_shared_calculator_warns_ratio_suspect_once_per_ticker_and_session(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from app.domain.services.cedear_overnight_gap import CedearOvernightGapCalculator

        calc = CedearOvernightGapCalculator()
        monkeypatch.setattr(Provider, "_CEDEAR_GAP_CALCULATOR", calc)
        t_now = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)  # BYMA CLOSED, US POST_MARKET
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t_now))
        monkeypatch.setattr(
            Provider,
            "_REAL_PRICES",
            {
                "SPY": {
                    "price": 21680.0,
                    "previous_close": 21500.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": datetime(2026, 12, 22, 21, 25, tzinfo=UTC).isoformat(),
                    "session_date": "2026-12-22",
                }
            },
        )
        monkeypatch.setattr(Provider, "_FX_STATE", (1751.30, 1700.0))
        monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", t_now - timedelta(seconds=30))
        # Absurd US price (2000 USD vs 21680 ARS / ratio 60 -> theoretical ~58376 -> > 1.45x)
        monkeypatch.setattr(
            Provider,
            "_US_PRICES",
            {
                "SPY": {
                    "price": 2000.0,
                    "market_time": datetime(2026, 12, 22, 21, 55, tzinfo=UTC).isoformat(),
                    "observed_at": (t_now - timedelta(seconds=30)).isoformat(),
                    "session": "POST_MARKET",
                    "source": "YAHOO_US_LIVE",
                }
            },
        )
        caplog.set_level(logging.WARNING, logger="investai.cedear_gap")

        g1 = Provider.compute_cedear_gap_payload("SPY")
        g2 = Provider.compute_cedear_gap_payload("SPY")

        assert g1["gap_reason"] == "RATIO_SUSPECT"
        assert g1["gap_pct"] is None
        assert g2["gap_reason"] == "RATIO_SUSPECT"
        warnings = [r for r in caplog.records if "cedear_gap_ratio_suspect" in r.getMessage()]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------------------------
# L-09 Tanda 4: RealBarsSink, pending queue, watermark, raw Yahoo fidelity, leader-only writes
# ---------------------------------------------------------------------------------------------


def _yahoo_chart_payload(
    bars: list[tuple[datetime, float | None, float | None, float | None, float | None, int | None]],
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "chart": {
            "result": [
                {
                    "meta": meta or {},
                    "timestamp": [int(ts.timestamp()) for ts, *_ in bars],
                    "indicators": {
                        "quote": [
                            {
                                "open": [o for _, o, _, _, _, _ in bars],
                                "high": [h for _, _, h, _, _, _ in bars],
                                "low": [lo for _, _, _, lo, _, _ in bars],
                                "close": [c for _, _, _, _, c, _ in bars],
                                "volume": [v for _, _, _, _, _, v in bars],
                            }
                        ]
                    },
                }
            ]
        }
    }


def _reset_bar_persist_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Provider, "_PENDING_PERSIST_BARS", [])
    monkeypatch.setattr(Provider, "_LAST_PERSISTED_BAR_TS", {})


class TestL09RealBarsLeaderSink:
    async def test_follower_never_invokes_bars_sink_or_yahoo(
        self,
        server: fakeredis.FakeServer,
        forbidden_http: ForbiddenHttp,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.domain.ports.market_state_store import TickOutcome
        from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator

        leader_client = fakeredis.FakeAsyncRedis(server=server)
        follower_client = fakeredis.FakeAsyncRedis(server=server)
        leader_store = RedisMarketStateStore(leader_client)
        follower_store = RedisMarketStateStore(follower_client)
        assert await leader_store.try_lead("other-leader") is True

        monkeypatch.setattr(Provider, "_LIVE_STATE", {})
        monkeypatch.setattr(Provider, "_BARS_CACHE", {})
        monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
        monkeypatch.setattr(Provider, "_REAL_PRICES", {})
        monkeypatch.setattr(Provider, "_STATE_STORE", follower_store)
        _reset_bar_persist_state(monkeypatch)

        bars_calls: list[Any] = []

        async def spy_bars_sink(bars: Any) -> int:
            bars_calls.append(list(bars))
            return len(bars)

        coordinator = MarketSyncCoordinator(follower_store, token="follower-worker")
        try:
            outcome = await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=spy_bars_sink,
            )
            assert outcome is TickOutcome.FOLLOWER
            assert bars_calls == []
            assert forbidden_http.created == 0
            assert Provider._PENDING_PERSIST_BARS == []
        finally:
            await leader_client.aclose()
            await follower_client.aclose()

    async def test_lost_lease_fetch_failed_and_exception_discard_pending_bars(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.domain.ports.market_state_store import RealBarInput, TickOutcome

        clock = {"now": datetime(2026, 12, 22, 16, 0, tzinfo=UTC)}
        _isolated_leader(monkeypatch, clock)
        _reset_bar_persist_state(monkeypatch)

        bar_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
        sample_bar = RealBarInput(
            ticker="GGAL",
            timeframe="5m",
            timestamp=bar_ts,
            open=5000.0,
            high=5050.0,
            low=4950.0,
            close=5025.0,
            volume=1200,
        )
        bars_calls: list[list[RealBarInput]] = []

        async def spy_bars_sink(bars: Any) -> int:
            bars_calls.append(list(bars))
            return len(bars)

        class _StubCoordinator:
            def __init__(self) -> None:
                self.next_outcome: TickOutcome | Exception = TickOutcome.LOST_LEASE
                self.enqueue_during_tick: bool = True

            @property
            def is_leader(self) -> bool:
                return self.next_outcome is TickOutcome.LEADER

            async def run_tick(self, *, fetch: Any, sink: Any, on_follow: Any) -> TickOutcome:
                if self.enqueue_during_tick:
                    Provider._PENDING_PERSIST_BARS.append(sample_bar)
                if isinstance(self.next_outcome, Exception):
                    raise self.next_outcome
                return self.next_outcome

            async def release(self) -> None:
                return None

        coord = _StubCoordinator()

        # 1. LOST_LEASE -> discarded
        coord.next_outcome = TickOutcome.LOST_LEASE
        assert (
            await Provider._run_coordinated_tick(
                coord, on_real_prices=None, on_connector_attempt=None, on_real_bars=spy_bars_sink
            )
            is TickOutcome.LOST_LEASE
        )
        assert bars_calls == []
        assert Provider._PENDING_PERSIST_BARS == []

        # 2. FETCH_FAILED -> discarded
        coord.next_outcome = TickOutcome.FETCH_FAILED
        assert (
            await Provider._run_coordinated_tick(
                coord, on_real_prices=None, on_connector_attempt=None, on_real_bars=spy_bars_sink
            )
            is TickOutcome.FETCH_FAILED
        )
        assert bars_calls == []
        assert Provider._PENDING_PERSIST_BARS == []

        # 3. Exception inside run_tick -> discarded
        coord.next_outcome = RuntimeError("coordinator exploded")
        with pytest.raises(RuntimeError, match="coordinator exploded"):
            await Provider._run_coordinated_tick(
                coord, on_real_prices=None, on_connector_attempt=None, on_real_bars=spy_bars_sink
            )
        assert bars_calls == []
        assert Provider._PENDING_PERSIST_BARS == []

        # 4. Subsequent LEADER tick with NO newly downloaded bars must NOT see discarded bars
        coord.enqueue_during_tick = False
        coord.next_outcome = TickOutcome.LEADER
        assert (
            await Provider._run_coordinated_tick(
                coord, on_real_prices=None, on_connector_attempt=None, on_real_bars=spy_bars_sink
            )
            is TickOutcome.LEADER
        )
        assert bars_calls == []

    async def test_bars_sink_failure_or_timeout_preserves_quotes_price_sync_and_loop_and_propagates_cancel(
        self,
        server: fakeredis.FakeServer,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from app.domain.ports.market_state_store import RealBarInput
        from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator

        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        clock = {"now": datetime(2026, 12, 22, 16, 0, tzinfo=UTC)}
        _isolated_leader(monkeypatch, clock, store=store)
        _reset_bar_persist_state(monkeypatch)
        monkeypatch.setattr(Provider, "SINK_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(Provider, "PREWARM_INTERVAL_SECONDS", 0.0)

        bar_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
        price_sync_calls: list[dict[str, dict[str, Any]]] = []
        tick_count = 0

        async def fake_leader_fetch(_attempt: Any = None) -> MarketSnapshot:
            nonlocal tick_count
            tick_count += 1
            Provider._PENDING_PERSIST_BARS.append(
                RealBarInput(
                    ticker="GGAL",
                    timeframe="5m",
                    timestamp=bar_ts + timedelta(minutes=5 * tick_count),
                    open=5000.0,
                    high=5050.0,
                    low=4950.0,
                    close=5025.0,
                    volume=100,
                )
            )
            return _snapshot(price=7000.0 + tick_count, generated_at=clock["now"])

        async def spy_price_sync(prices: dict[str, dict[str, Any]]) -> int:
            price_sync_calls.append(prices)
            return len(prices)

        async def failing_bars_sink(_bars: Any) -> int:
            if tick_count == 1:
                raise RuntimeError("postgresql://user:supersecret@host/db failed")
            if tick_count == 2:
                await asyncio.sleep(5)
                return 0
            raise asyncio.CancelledError()

        monkeypatch.setattr(Provider, "run_leader_fetch", fake_leader_fetch)
        coordinator = MarketSyncCoordinator(store, token="leader-a")
        caplog.set_level(logging.WARNING, logger="investai.market_data")

        try:
            with pytest.raises(asyncio.CancelledError):
                await Provider._coordinated_loop(
                    coordinator,
                    on_real_prices=spy_price_sync,
                    on_connector_attempt=None,
                    on_real_bars=failing_bars_sink,
                )

            # Ticks 1 (exception) and 2 (timeout) did NOT stop quotes publication or MarketPriceSync,
            # loop reached tick 3, and CancelledError propagated cleanly.
            assert tick_count == 3
            assert len(price_sync_calls) == 3
            stored = await store.load_snapshot()
            assert stored is not None
            assert stored.real_prices["GGAL"]["price"] == 7003.0

            warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
            assert any("market_real_bars_sink_failed" in w for w in warnings)
            assert any("market_real_bars_sink_timeout" in w for w in warnings)
            assert not any("supersecret" in w for w in warnings)
            # Failed ticks must NOT advance watermark
            assert Provider._LAST_PERSISTED_BAR_TS == {}
        finally:
            await client.aclose()

    async def test_get_real_bars_never_writes_directly_and_cache_or_redis_hits_do_not_reenqueue(
        self,
        server: fakeredis.FakeServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        # Tue 15:00 UTC = 12:00 ART (BYMA CORE)
        clock = {"now": datetime(2026, 12, 22, 15, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock, store=store)
        _reset_bar_persist_state(monkeypatch)

        t1 = datetime(2026, 12, 22, 13, 30, tzinfo=UTC)
        t2 = datetime(2026, 12, 22, 13, 35, tzinfo=UTC)
        http.routes["GGAL.BA"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [
                    (t1, 5000.0, 5050.0, 4980.0, 5020.0, 1000),
                    (t2, 5020.0, 5060.0, 5010.0, 5040.0, 1500),
                ]
            ),
        )

        try:
            # 1. Leader fresh download -> enqueues pending bars, writes nothing to DB
            bars1 = await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)
            assert len(bars1) >= 2
            assert len(Provider._PENDING_PERSIST_BARS) == 2

            # Drain and verify local _BARS_CACHE hit does NOT re-enqueue
            Provider._PENDING_PERSIST_BARS.clear()
            bars2 = await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)
            assert len(bars2) >= 2
            assert Provider._PENDING_PERSIST_BARS == []

            # Clear local cache so Redis store.get_bars hits -> must NOT re-enqueue
            Provider._BARS_CACHE.clear()
            bars3 = await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)
            assert len(bars3) >= 2
            assert Provider._PENDING_PERSIST_BARS == []

            # Non-leader on-demand download (KO) -> must NOT enqueue
            http.routes["KO.BA"] = _FakeHttpResponse(
                200,
                _yahoo_chart_payload(
                    [
                        (t1, 16000.0, 16100.0, 15950.0, 16050.0, 500),
                        (t2, 16050.0, 16150.0, 16020.0, 16100.0, 600),
                    ]
                ),
            )
            ko_bars = await Provider.fetch_live_historical_bars("KO", "1D", as_leader=False)
            assert len(ko_bars) >= 2
            assert Provider._PENDING_PERSIST_BARS == []
        finally:
            await client.aclose()

    async def test_watermark_advances_only_after_commit_never_past_unclosed_bar(
        self,
        server: fakeredis.FakeServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator

        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        # 14:14 ART = 17:14 UTC: bar at 13:35 ART (16:35 UTC) is closed (+35m = 17:10 <= 17:14),
        # bar at 13:40 ART (16:40 UTC) is NOT closed (+35m = 17:15 > 17:14).
        bar_closed = datetime(2026, 12, 22, 16, 35, tzinfo=UTC)
        bar_pending = datetime(2026, 12, 22, 16, 40, tzinfo=UTC)
        clock = {"now": datetime(2026, 12, 22, 17, 14, tzinfo=UTC)}
        universe = [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            }
        ]
        http, _ = _isolated_leader(monkeypatch, clock, store=store, universe=universe)
        _reset_bar_persist_state(monkeypatch)
        monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("GGAL",))
        monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1D",))
        http.routes["GGAL.BA"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [
                    (bar_closed, 5000.0, 5020.0, 4990.0, 5010.0, 100),
                    (bar_pending, 5010.0, 5030.0, 5000.0, 5025.0, 200),
                ]
            ),
        )
        coordinator = MarketSyncCoordinator(store, token="leader-wm")
        committed_batches: list[list[datetime]] = []
        should_fail = {"flag": True}

        async def controlled_bars_sink(bars: Any) -> int:
            if should_fail["flag"]:
                raise RuntimeError("db commit failed")
            committed_batches.append([b.timestamp for b in bars])
            return len(bars)

        try:
            # Tick 1: sink fails -> watermark MUST NOT advance
            await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=controlled_bars_sink,
            )
            assert committed_batches == []
            assert Provider._LAST_PERSISTED_BAR_TS == {}

            # Tick 2: expire cache (25s later -> 17:14:25 UTC, still before 17:15!), sink succeeds
            clock["now"] = datetime(2026, 12, 22, 17, 14, 25, tzinfo=UTC)
            Provider._BARS_CACHE.clear()
            await client.flushdb()
            should_fail["flag"] = False
            await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=controlled_bars_sink,
            )
            assert len(committed_batches) == 1
            assert [ts.astimezone(UTC) for ts in committed_batches[0]] == [bar_closed]
            assert Provider._LAST_PERSISTED_BAR_TS[("GGAL", "5m")] == bar_closed

            # Tick 3: advance clock to 17:15:00 UTC -> bar_pending is now closed (+35m = 17:15)!
            clock["now"] = datetime(2026, 12, 22, 17, 15, 0, tzinfo=UTC)
            Provider._BARS_CACHE.clear()
            await client.flushdb()
            await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=controlled_bars_sink,
            )
            assert len(committed_batches) == 2
            assert [ts.astimezone(UTC) for ts in committed_batches[1]] == [bar_pending]
            assert Provider._LAST_PERSISTED_BAR_TS[("GGAL", "5m")] == bar_pending
        finally:
            await client.aclose()

    async def test_yahoo_closing_marker_is_not_queued_as_a_5m_bar(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # After the close Yahoo appends the day's last price as a flat zero-volume 17:00 ART
        # point, and removes it the next day: it is not a candle.
        clock = {"now": datetime(2026, 12, 22, 21, 40, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock)
        _reset_bar_persist_state(monkeypatch)
        quiet = datetime(2026, 12, 22, 19, 50, tzinfo=UTC)
        last = datetime(2026, 12, 22, 19, 55, tzinfo=UTC)
        marker = datetime(2026, 12, 22, 20, 0, tzinfo=UTC)
        http.routes["range=1d&interval=5m"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [
                    (quiet, 5490.0, 5490.0, 5490.0, 5490.0, 0),
                    (last, 5490.0, 5495.0, 5485.0, 5495.0, 14527),
                    (marker, 5480.0, 5480.0, 5480.0, 5480.0, 0),
                ]
            ),
        )

        await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)

        queued = [b.timestamp.astimezone(UTC) for b in Provider._PENDING_PERSIST_BARS]
        assert queued == [quiet, last]

    async def test_persisted_bars_keep_original_yahoo_values_unaffected_by_display_mutations(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = {"now": datetime(2026, 12, 22, 16, 0, tzinfo=UTC)}
        http, _ = _isolated_leader(monkeypatch, clock)
        _reset_bar_persist_state(monkeypatch)

        # Real price differs wildly from Yahoo bar close -> _anchor_last_bar modifies display bar
        Provider._REAL_PRICES["GGAL"] = {
            "price": 5300.0,
            "previous_close": 4950.0,
            "source": "YAHOO_LIVE",
            "observed_at": clock["now"].isoformat(),
        }
        t1 = datetime(2026, 12, 22, 13, 30, tzinfo=UTC)
        t2 = datetime(2026, 12, 22, 13, 35, tzinfo=UTC)
        # meta.regularMarketOpen = 5200.0 -> _download_intraday_session modifies first display bar!
        http.routes["range=1d&interval=5m"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [
                    (t1, 5000.1234, 5010.0, 4990.0, 5005.0, 1100),
                    (t2, 5005.0, 5020.0, 5000.0, 5015.0, 1200),
                ],
                meta={"regularMarketOpen": 5200.0, "currency": "ARS"},
            ),
        )
        day_prev = datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
        http.routes["range=1mo&interval=1d"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [(day_prev, 4900.0, 4960.0, 4880.0, 4950.0, 90000)],
                meta={"currency": "ARS"},
            ),
        )

        # 1D (5m)
        display_1d = await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)
        # Display response keeps existing mutation behavior (official open + anchored close)
        assert display_1d[0]["open"] == 5200.0
        assert display_1d[0]["high"] == 5200.0
        assert display_1d[-1]["close"] == 5300.0

        # Pending raw bars preserve ORIGINAL Yahoo values!
        raw_5m = [b for b in Provider._PENDING_PERSIST_BARS if b.timeframe == "5m"]
        assert len(raw_5m) == 2
        assert raw_5m[0].open == 5000.1234
        assert raw_5m[0].high == 5010.0
        assert raw_5m[0].low == 4990.0
        assert raw_5m[0].close == 5005.0
        assert raw_5m[1].close == 5015.0

        # 1M (1d)
        display_1m = await Provider.fetch_live_historical_bars("GGAL", "1M", as_leader=True)
        assert display_1m[-1]["close"] == 5300.0  # anchored for display
        raw_1d = [b for b in Provider._PENDING_PERSIST_BARS if b.timeframe == "1d"]
        assert len(raw_1d) == 1
        assert raw_1d[0].close == 4950.0  # untouched original Yahoo close

    async def test_parse_yahoo_chart_null_fill_mark_stays_internal_and_excludes_only_filled_bars(
        self,
        server: fakeredis.FakeServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator

        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        clock = {"now": datetime(2026, 12, 22, 17, 0, tzinfo=UTC)}
        universe = [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            }
        ]
        http, _ = _isolated_leader(monkeypatch, clock, store=store, universe=universe)
        _reset_bar_persist_state(monkeypatch)
        monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("GGAL",))
        monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1D",))

        t1 = datetime(2026, 12, 22, 13, 30, tzinfo=UTC)
        t2 = datetime(2026, 12, 22, 13, 35, tzinfo=UTC)
        t3 = datetime(2026, 12, 22, 13, 40, tzinfo=UTC)
        payload = _yahoo_chart_payload(
            [
                # Valid bar with volume == 0 (reported by Yahoo -> NOT null!)
                (t1, 5000.0, 5020.0, 4990.0, 5010.0, 0),
                # Null volume -> filled with 10000 for display, MUST NOT be persisted
                (t2, 5010.0, 5030.0, 5000.0, 5020.0, None),
                # Null open -> filled with close for display, MUST NOT be persisted
                (t3, None, 5040.0, 5010.0, 5030.0, 500),
            ]
        )
        http.routes["GGAL.BA"] = _FakeHttpResponse(200, payload)

        expected_public_keys = {
            "timestamp",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "vwap",
            "is_market_open",
            "data_source",
        }
        # Direct _parse_yahoo_chart keeps exact public keys and volume=10000 display fill
        _, parsed_display = Provider._parse_yahoo_chart(payload, UTC)
        assert len(parsed_display) == 3
        assert parsed_display[0]["volume"] == 0
        assert parsed_display[1]["volume"] == 10000
        assert parsed_display[2]["open"] == 5030.0
        for bar in parsed_display:
            assert set(bar.keys()) == expected_public_keys

        sent_to_sink: list[Any] = []

        async def capture_sink(bars: Any) -> int:
            sent_to_sink.extend(bars)
            return len(bars)

        coordinator = MarketSyncCoordinator(store, token="leader-nulls")
        try:
            await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=capture_sink,
            )

            # Only t1 (volume == 0, no null-filled fields) reaches the sink
            assert len(sent_to_sink) == 1
            assert sent_to_sink[0].timestamp.astimezone(UTC) == t1
            assert sent_to_sink[0].volume == 0

            # Local cache AND Redis cache contain ZERO internal mark keys and decode cleanly
            cached_bars = Provider._BARS_CACHE["GGAL:1D"][2]
            for bar in cached_bars:
                assert set(bar.keys()) == expected_public_keys
            redis_entry = await store.get_bars("GGAL", "1D")
            assert redis_entry is not None
            for bar in redis_entry.bars:
                assert set(bar.keys()) == expected_public_keys
            assert codec.decode_bars(codec.encode_bars(redis_entry)) == redis_entry
        finally:
            await client.aclose()

    async def test_us_usd_bars_are_never_enqueued_or_sent_to_bars_sink(
        self,
        server: fakeredis.FakeServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator

        client = fakeredis.FakeAsyncRedis(server=server)
        store = RedisMarketStateStore(client)
        # Outside BYMA CORE (22:00 UTC = 19:00 ART = 17:00 ET US POST_MARKET) so US 5m fetch runs
        clock = {"now": datetime(2026, 12, 22, 22, 0, tzinfo=UTC)}
        universe = [
            {
                "ticker": "AAPL",
                "name": "Apple CEDEAR",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 15120.0,
            }
        ]
        http, _ = _isolated_leader(monkeypatch, clock, store=store, universe=universe)
        _reset_bar_persist_state(monkeypatch)
        monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("AAPL",))
        monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1D",))

        us_pt = datetime(2026, 12, 22, 21, 55, tzinfo=UTC)
        http.routes["includePrePost=true"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [(us_pt, 230.0, 231.0, 229.5, 230.5, 50000)],
                meta={"currency": "USD"},
            ),
        )
        t1 = datetime(2026, 12, 22, 13, 30, tzinfo=UTC)
        t2 = datetime(2026, 12, 22, 13, 35, tzinfo=UTC)
        http.routes["AAPL.BA?range=1d&interval=5m"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [
                    (t1, 15100.0, 15150.0, 15080.0, 15120.0, 1000),
                    (t2, 15120.0, 15160.0, 15100.0, 15140.0, 1200),
                ],
                meta={"currency": "ARS"},
            ),
        )
        http.routes["AAPL.BA?range=5d&interval=1d"] = _FakeHttpResponse(
            200,
            _yahoo_chart_payload(
                [(t1, 15100.0, 15160.0, 15080.0, 15140.0, 2200)],
                meta={"regularMarketPrice": 15140.0, "currency": "ARS"},
            ),
        )

        sent_to_sink: list[Any] = []

        async def capture_sink(bars: Any) -> int:
            sent_to_sink.extend(bars)
            return len(bars)

        coordinator = MarketSyncCoordinator(store, token="leader-us")
        try:
            await Provider._run_coordinated_tick(
                coordinator,
                on_real_prices=None,
                on_connector_attempt=None,
                on_real_bars=capture_sink,
            )
            # US quote was fetched, but ONLY BYMA ARS bars (AAPL.BA, ~15120 ARS) reached the sink
            assert Provider._US_PRICES["AAPL"]["price"] == 230.5
            assert len(sent_to_sink) == 2
            assert all(b.open > 10000.0 for b in sent_to_sink)
            assert all(b.currency != "USD" for b in sent_to_sink)
        finally:
            await client.aclose()
