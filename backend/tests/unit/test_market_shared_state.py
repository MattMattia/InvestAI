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
