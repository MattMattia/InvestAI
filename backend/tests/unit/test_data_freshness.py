"""
Real-price freshness classification (L-03, T-1.1.8): LIVE while the last real price is
recent, DELAYED past the delay threshold, STALE past the TTL or when no real price exists.
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from app.domain.services.data_freshness import (
    DataFreshness,
    FreshnessPolicy,
    classify_freshness,
    freshness_status,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
POLICY = FreshnessPolicy(delayed_after_seconds=90, stale_after_seconds=600)


@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [
        (0, DataFreshness.LIVE),
        (90, DataFreshness.LIVE),
        (91, DataFreshness.DELAYED),
        (600, DataFreshness.DELAYED),
        (601, DataFreshness.STALE),
        (86_400, DataFreshness.STALE),
    ],
)
def test_classification_boundaries(age_seconds: int, expected: DataFreshness):
    last = NOW - timedelta(seconds=age_seconds)

    assert classify_freshness(last, NOW, POLICY) is expected


def test_no_real_price_ever_is_stale():
    assert classify_freshness(None, NOW, POLICY) is DataFreshness.STALE


def test_update_after_now_counts_as_live():
    # Clock skew between the sync task and the reader never reports a negative age.
    assert classify_freshness(NOW + timedelta(seconds=5), NOW, POLICY) is DataFreshness.LIVE


def test_timezones_are_compared_as_instants():
    art = timezone(timedelta(hours=-3))
    last = (NOW - timedelta(seconds=30)).astimezone(art)

    assert classify_freshness(last, NOW, POLICY) is DataFreshness.LIVE


@pytest.mark.parametrize("naive_arg", ["last", "now"])
def test_naive_datetimes_are_rejected(naive_arg: str):
    last = NOW - timedelta(seconds=30)
    now = NOW
    if naive_arg == "last":
        last = last.replace(tzinfo=None)
    else:
        now = now.replace(tzinfo=None)

    with pytest.raises(ValueError, match="timezone-aware"):
        classify_freshness(last, now, POLICY)


@pytest.mark.parametrize(
    ("delayed", "stale"),
    [(0, 600), (-1, 600), (90, 0), (600, 600), (700, 600), (float("nan"), 600), (90, float("inf"))],
)
def test_invalid_policies_are_rejected(delayed: float, stale: float):
    with pytest.raises(ValueError):
        FreshnessPolicy(delayed_after_seconds=delayed, stale_after_seconds=stale)


def test_status_payload_exposes_ttl_timestamp_and_classification():
    last = NOW - timedelta(seconds=120)

    status = freshness_status(last, NOW, POLICY)

    assert status.to_payload() == {
        "data_freshness": "DELAYED",
        "last_real_update_at": "2026-11-10T14:58:00+00:00",
        "stale_after_seconds": 600,
        "delayed_after_seconds": 90,
        "age_seconds": 120.0,
    }


def test_status_payload_without_real_price():
    payload = freshness_status(None, NOW, POLICY).to_payload()

    assert payload["data_freshness"] == "STALE"
    assert payload["last_real_update_at"] is None
    assert payload["age_seconds"] is None


def test_startup_policy_comes_from_settings(monkeypatch: pytest.MonkeyPatch):
    from app import main

    monkeypatch.setattr(main.settings, "MARKET_DATA_DELAYED_AFTER_SECONDS", 30.0)
    monkeypatch.setattr(main.settings, "MARKET_DATA_STALE_AFTER_SECONDS", 120.0)

    assert main._market_freshness_policy() == FreshnessPolicy(30.0, 120.0)


def test_startup_rejects_a_ttl_below_the_delay_threshold(monkeypatch: pytest.MonkeyPatch):
    from app import main

    monkeypatch.setattr(main.settings, "MARKET_DATA_DELAYED_AFTER_SECONDS", 600.0)
    monkeypatch.setattr(main.settings, "MARKET_DATA_STALE_AFTER_SECONDS", 90.0)

    with pytest.raises(ValueError, match="lower than stale_after_seconds"):
        main._market_freshness_policy()


def test_api_schema_accepts_exactly_the_domain_values():
    from typing import get_args

    from app.schemas.market_data import MarketDataFreshnessDTO

    annotation = MarketDataFreshnessDTO.model_fields["data_freshness"].annotation
    assert set(get_args(annotation)) == {member.value for member in DataFreshness}
