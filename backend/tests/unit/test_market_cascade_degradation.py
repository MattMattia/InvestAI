"""
Progressive degradation of the 4-level market cascade (L-03, T-1.1.10):
Yahoo (.BA) -> Google (:BCBA) -> DolarApi (FX leg) -> Live State Ratchet.

One parametrized case per transition: each level succeeds, or fails (timeout, HTTP error,
malformed body) and hands over to the next one. The clock is injected; nothing sleeps.
"""

from typing import Any

import pytest
from app.domain.services.data_freshness import DataFreshness
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider

from tests.unit.test_market_freshness import FakeClock, clock  # noqa: F401  # fixture
from tests.unit.test_market_live_feed import (  # noqa: F401  # `feed` is a fixture
    NVDA_REAL_OPEN,
    NVDA_REAL_PRICE,
    NVDA_STALE_SEED,
    FakeResponse,
    FakeYahoo,
    _daily_quote_payload,
    feed,
)

pytestmark = pytest.mark.unit

YAHOO = "NVDA.BA"
GOOGLE = "quote/NVDA:BCBA"
DOLAR_API = "dolarapi.com"
GOOGLE_PRICE = 12210.0
PREVIOUS_CLOSE = 12400.0
LIVE_FX = (1712.5, 1603.25)
LAST_KNOWN_FX = (1690.0, 1595.0)

TIMEOUT = None  # no route: the fake raises httpx.ConnectTimeout


def _yahoo_ok() -> FakeResponse:
    return FakeResponse(
        200, _daily_quote_payload(NVDA_REAL_PRICE, NVDA_REAL_OPEN, previous_close=PREVIOUS_CLOSE)
    )


def _google_ok() -> FakeResponse:
    return FakeResponse(200, text=f'nvda <div data-last-price="{GOOGLE_PRICE}">')


def _dolar_api_ok() -> FakeResponse:
    return FakeResponse(
        200,
        [
            {"casa": "contadoconliqui", "venta": LIVE_FX[0]},
            {"casa": "bolsa", "venta": LIVE_FX[1]},
        ],
    )


YAHOO_FAILURES = {
    "timeout": TIMEOUT,
    "http_503": FakeResponse(503, {}),
    "malformed": FakeResponse(200, {"chart": {"result": []}}),
}
GOOGLE_FAILURES = {
    "timeout": TIMEOUT,
    "http_503": FakeResponse(503, text=""),
    "malformed": FakeResponse(200, text="nvda <div>no price here</div>"),
}
DOLAR_API_FAILURES = {
    "timeout": TIMEOUT,
    "http_503": FakeResponse(503, []),
    "malformed": FakeResponse(200, {"error": "unexpected shape"}),
}


def _route(feed: FakeYahoo, fragment: str, response: FakeResponse | None) -> None:  # noqa: F811
    if response is None:
        feed.routes.pop(fragment, None)
    else:
        feed.routes[fragment] = response


async def _prime_real_price(feed: FakeYahoo, clock: FakeClock, age_seconds: float) -> None:  # noqa: F811
    """A real Yahoo price observed at T0, then the clock moves forward."""
    _route(feed, YAHOO, _yahoo_ok())
    await Provider.fetch_live_quotes_batch(force_refresh=True)
    feed.routes.clear()
    clock.advance(age_seconds)


# --- Price levels: Yahoo -> Google -> Ratchet ---------------------------------------------

PRICE_CASES: list[Any] = [
    pytest.param(
        _yahoo_ok(), None, False, "YAHOO_LIVE", NVDA_REAL_PRICE, DataFreshness.LIVE,
        id="L1-yahoo-success",
    ),
    *(
        pytest.param(
            failure, _google_ok(), False, "GOOGLE_BCBA_LIVE", GOOGLE_PRICE, DataFreshness.LIVE,
            id=f"L1-yahoo-{kind}->L2-google-success",
        )
        for kind, failure in YAHOO_FAILURES.items()
    ),
    *(
        pytest.param(
            TIMEOUT, failure, True, "YAHOO_LIVE", NVDA_REAL_PRICE, DataFreshness.DELAYED,
            id=f"L2-google-{kind}->L4-ratchet-hit",
        )
        for kind, failure in GOOGLE_FAILURES.items()
    ),
    pytest.param(
        TIMEOUT, TIMEOUT, False, None, NVDA_STALE_SEED, DataFreshness.STALE,
        id="L4-ratchet-miss->calibrated-seed",
    ),
]  # fmt: skip


@pytest.mark.parametrize(
    ("yahoo", "google", "prior_real_price", "real_source", "served_price", "freshness"),
    PRICE_CASES,
)
async def test_price_cascade_degrades_one_level_at_a_time(
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,  # noqa: F811
    yahoo: FakeResponse | None,
    google: FakeResponse | None,
    prior_real_price: bool,
    real_source: str | None,
    served_price: float,
    freshness: DataFreshness,
):
    if prior_real_price:
        await _prime_real_price(feed, clock, age_seconds=300)
    _route(feed, YAHOO, yahoo)
    _route(feed, GOOGLE, google)

    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert batch["NVDA"]["base_price"] == served_price
    assert batch["data_freshness"] == freshness
    snapshot = Provider.real_price_snapshot()
    if real_source is None:
        # A seed is served for display but is never published as a real price.
        assert "NVDA" not in snapshot
        assert batch["last_real_update_at"] is None
    else:
        assert snapshot["NVDA"]["source"] == real_source
        assert snapshot["NVDA"]["price"] == served_price


async def test_yahoo_success_wins_even_when_google_also_answers(
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,  # noqa: F811
):
    _route(feed, YAHOO, _yahoo_ok())
    _route(feed, GOOGLE, _google_ok())

    await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert Provider.real_price_snapshot()["NVDA"]["source"] == "YAHOO_LIVE"
    assert not any(GOOGLE in url for url in feed.requested)


# --- FX level: DolarApi -> last known rates ----------------------------------------------

FX_CASES: list[Any] = [
    pytest.param(_dolar_api_ok(), LIVE_FX, id="L3-dolarapi-success"),
    *(
        pytest.param(failure, LAST_KNOWN_FX, id=f"L3-dolarapi-{kind}->L4-ratchet-last-known-fx")
        for kind, failure in DOLAR_API_FAILURES.items()
    ),
]


@pytest.mark.parametrize(("dolar_api", "expected_fx"), FX_CASES)
async def test_fx_leg_degrades_to_the_last_known_rates(
    monkeypatch: pytest.MonkeyPatch,
    feed: FakeYahoo,  # noqa: F811
    clock: FakeClock,  # noqa: F811
    dolar_api: FakeResponse | None,
    expected_fx: tuple[float, float],
):
    monkeypatch.setattr(Provider, "_FX_STATE", LAST_KNOWN_FX)
    _route(feed, YAHOO, _yahoo_ok())
    _route(feed, DOLAR_API, dolar_api)

    batch = await Provider.fetch_live_quotes_batch(force_refresh=True)

    assert (batch["ccl_rate"], batch["mep_rate"]) == expected_fx
    assert (batch["NVDA"]["ccl_rate"], batch["NVDA"]["mep_rate"]) == expected_fx
    # The FX leg never changes the classification of the real prices.
    assert batch["data_freshness"] == DataFreshness.LIVE
