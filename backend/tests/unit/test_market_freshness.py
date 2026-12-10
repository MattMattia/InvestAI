"""
Live State Ratchet freshness (L-03, T-1.1.8): a total outage of every connector keeps the
last real price but moves its classification LIVE -> DELAYED -> STALE deterministically,
driven by an injected clock (no sleeps).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.domain.services.data_freshness import DataFreshness, FreshnessPolicy
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider

from tests.unit.test_market_live_feed import (  # noqa: F401  # `feed` is a fixture
    NVDA_REAL_OPEN,
    NVDA_REAL_PRICE,
    FakeResponse,
    FakeYahoo,
    _daily_quote_payload,
    feed,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
POLICY = FreshnessPolicy(delayed_after_seconds=90, stale_after_seconds=600)


class FakeClock:
    """Deterministic UTC clock that only moves when the test advances it."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, feed: FakeYahoo) -> FakeClock:  # noqa: F811
    fake = FakeClock(T0)
    monkeypatch.setattr(Provider, "_CLOCK", fake)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_FRESHNESS", None)
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "FRESHNESS_POLICY", POLICY)
    return fake


def _serve_real_nvda(feed: FakeYahoo) -> None:  # noqa: F811
    feed.routes["NVDA.BA"] = FakeResponse(
        200, _daily_quote_payload(NVDA_REAL_PRICE, NVDA_REAL_OPEN, previous_close=12400.0)
    )


async def test_total_outage_moves_live_to_delayed_to_stale(
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
):
    _serve_real_nvda(feed)
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)
    assert batch["data_freshness"] == DataFreshness.LIVE
    assert batch["last_real_update_at"] == T0.isoformat()
    assert batch["stale_after_seconds"] == 600

    feed.routes.clear()  # Yahoo, Google and DolarApi all time out from now on
    expected = [
        (90, DataFreshness.LIVE),
        (1, DataFreshness.DELAYED),
        (509, DataFreshness.DELAYED),
        (1, DataFreshness.STALE),
        (3600, DataFreshness.STALE),
    ]
    for step_seconds, freshness in expected:
        clock.advance(step_seconds)
        batch = await Provider.fetch_live_quotes_batch(force_refresh=True)
        assert batch["data_freshness"] == freshness, f"after +{step_seconds}s"
        # The outage never moves the timestamp of the last real price.
        assert batch["last_real_update_at"] == T0.isoformat()

    # The ratchet still serves the last real price while flagging it as STALE.
    assert batch["NVDA"]["base_price"] == NVDA_REAL_PRICE
    assert Provider.real_price_snapshot()["NVDA"]["observed_at"] == T0.isoformat()


async def test_recovery_after_stale_returns_to_live(feed: FakeYahoo, clock: FakeClock):  # noqa: F811
    _serve_real_nvda(feed)
    await Provider.fetch_live_quotes_batch(force_refresh=True)
    feed.routes.clear()
    clock.advance(601)
    assert Provider.freshness_status().data_freshness is DataFreshness.STALE

    _serve_real_nvda(feed)
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert batch["data_freshness"] == DataFreshness.LIVE
    assert batch["last_real_update_at"] == clock.now.isoformat()


async def test_outage_from_cold_start_is_stale(feed: FakeYahoo, clock: FakeClock):  # noqa: F811
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert batch["data_freshness"] == DataFreshness.STALE
    assert batch["last_real_update_at"] is None
    assert Provider.real_price_snapshot() == {}


async def test_micro_ticks_do_not_refresh_the_real_update_timestamp(
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
):
    _serve_real_nvda(feed)
    await Provider.fetch_live_quotes_batch(force_refresh=True)
    feed.routes.clear()

    clock.advance(120)
    for _ in range(10):  # cached reads inside the sync window only add simulated ticks
        await Provider.fetch_live_quotes_batch(["NVDA"])

    status = Provider.freshness_status()
    assert status.last_real_update_at == T0
    assert status.data_freshness is DataFreshness.DELAYED


async def test_sync_cycle_logs_once_when_prices_turn_stale(
    monkeypatch: pytest.MonkeyPatch,
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("NVDA",))
    monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1M",))
    _serve_real_nvda(feed)
    await Provider.run_sync_cycle(force_quotes=True)
    feed.routes.clear()
    clock.advance(601)

    with caplog.at_level("WARNING", logger="investai.market_data"):
        await Provider.run_sync_cycle(force_quotes=True)
        await Provider.run_sync_cycle(force_quotes=True)

    stale_logs = [r for r in caplog.records if "market_real_prices_stale" in r.getMessage()]
    assert len(stale_logs) == 1


async def test_sink_receives_the_real_snapshot_with_its_observation_time(
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("NVDA",))
    monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1M",))
    _serve_real_nvda(feed)
    published: list[dict[str, Any]] = []

    async def sink(prices: dict[str, Any]) -> None:
        published.append(prices)

    await Provider.run_sync_cycle(force_quotes=True, on_real_prices=sink)

    assert published[0]["NVDA"]["observed_at"] == T0.isoformat()


async def test_each_quote_carries_its_own_freshness(feed: FakeYahoo, clock: FakeClock):  # noqa: F811
    _serve_real_nvda(feed)
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    # NVDA has a real price; every other ticker is served from the calibrated seed.
    assert batch["NVDA"]["data_freshness"] == DataFreshness.LIVE
    assert batch["NVDA"]["last_real_update_at"] == T0.isoformat()
    seeded = next(q for q in batch["quotes"] if q["ticker"] != "NVDA")
    assert seeded["data_freshness"] == DataFreshness.STALE
    assert seeded["last_real_update_at"] is None

    feed.routes.clear()
    clock.advance(601)
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)
    assert batch["NVDA"]["data_freshness"] == DataFreshness.STALE


async def test_fx_freshness_is_tracked_apart_from_prices(feed: FakeYahoo, clock: FakeClock):  # noqa: F811
    _serve_real_nvda(feed)
    feed.routes["dolarapi.com"] = FakeResponse(
        200, [{"casa": "contadoconliqui", "venta": 1700.0}, {"casa": "bolsa", "venta": 1600.0}]
    )
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)
    assert batch["fx_data_freshness"] == DataFreshness.LIVE
    assert batch["fx_last_real_update_at"] == T0.isoformat()

    del feed.routes["dolarapi.com"]  # only DolarApi goes down
    clock.advance(601)
    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert batch["data_freshness"] == DataFreshness.LIVE
    assert batch["fx_data_freshness"] == DataFreshness.STALE
    assert (batch["ccl_rate"], batch["mep_rate"]) == (1700.0, 1600.0)


async def test_fx_rates_never_update_only_half_of_the_pair(
    monkeypatch: pytest.MonkeyPatch,
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
):
    monkeypatch.setattr(Provider, "_FX_STATE", (1690.0, 1595.0))
    feed.routes["dolarapi.com"] = FakeResponse(
        200, [{"casa": "contadoconliqui", "venta": 1700.0}, {"casa": "bolsa", "venta": None}]
    )

    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert (batch["ccl_rate"], batch["mep_rate"]) == (1690.0, 1595.0)
    assert batch["fx_last_real_update_at"] is None


async def test_stale_warning_fires_even_when_the_refresh_raises(
    monkeypatch: pytest.MonkeyPatch,
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
):
    async def broken_refresh(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("event loop overloaded")

    monkeypatch.setattr(Provider, "_refresh_prewarm_set", broken_refresh)

    with caplog.at_level("WARNING", logger="investai.market_data"), pytest.raises(RuntimeError):
        await Provider.run_sync_cycle(force_quotes=True)

    assert any("market_real_prices_stale" in r.getMessage() for r in caplog.records)
