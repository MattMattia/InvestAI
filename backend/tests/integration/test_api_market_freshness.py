"""
Real-price freshness in the API (L-03, T-1.1.8): GET /market/live-quotes and
GET /market/freshness expose last_real_update_at, stale_after_seconds and data_freshness
inside the success envelope, so the Monitor and MTM Valuation views can warn on STALE.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
POLICY = FreshnessPolicy(delayed_after_seconds=90, stale_after_seconds=600)
FRESHNESS_KEYS = {
    "data_freshness",
    "last_real_update_at",
    "stale_after_seconds",
    "delayed_after_seconds",
    "age_seconds",
    "fx_data_freshness",
    "fx_last_real_update_at",
}


@pytest.fixture
def frozen_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Provider, "_CLOCK", lambda: NOW)
    monkeypatch.setattr(Provider, "FRESHNESS_POLICY", POLICY)
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)

    async def fake_batch(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"quotes": [], "ccl_rate": 1668.0, "mep_rate": 1581.0}

    monkeypatch.setattr(Provider, "fetch_live_quotes_batch", fake_batch)


@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [(None, "STALE"), (30, "LIVE"), (300, "DELAYED"), (900, "STALE")],
)
async def test_live_quotes_exposes_freshness(
    monkeypatch: pytest.MonkeyPatch,
    async_client: httpx.AsyncClient,
    frozen_freshness: None,
    age_seconds: int | None,
    expected: str,
):
    last = None if age_seconds is None else NOW - timedelta(seconds=age_seconds)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", last)

    response = await async_client.get("/api/v1/market/live-quotes")

    assert response.status_code == 200
    data = response.json()["data"]
    assert FRESHNESS_KEYS <= set(data)
    assert data["data_freshness"] == expected
    assert data["stale_after_seconds"] == 600
    assert data["last_real_update_at"] == (last.isoformat() if last else None)


async def test_freshness_endpoint_is_public_and_enveloped(
    monkeypatch: pytest.MonkeyPatch,
    async_client: httpx.AsyncClient,
    frozen_freshness: None,
):
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", NOW - timedelta(seconds=601))

    response = await async_client.get("/api/v1/market/freshness")  # no credentials

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["meta"]["request_id"]
    assert body["data"] == {
        "data_freshness": "STALE",
        "last_real_update_at": (NOW - timedelta(seconds=601)).isoformat().replace("+00:00", "Z"),
        "stale_after_seconds": 600.0,
        "delayed_after_seconds": 90.0,
        "age_seconds": 601.0,
        "fx_data_freshness": "STALE",
        "fx_last_real_update_at": None,
    }


async def test_freshness_endpoint_does_not_contact_providers(
    monkeypatch: pytest.MonkeyPatch,
    async_client: httpx.AsyncClient,
    frozen_freshness: None,
):
    async def forbidden(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("freshness must be read from memory, not fetched")

    monkeypatch.setattr(Provider, "fetch_live_quotes_batch", forbidden)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)

    response = await async_client.get("/api/v1/market/freshness")

    assert response.status_code == 200
    assert response.json()["data"]["data_freshness"] == "STALE"
