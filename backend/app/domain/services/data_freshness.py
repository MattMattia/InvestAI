"""
Real-price freshness for the Live State Ratchet (L-03, T-1.1.8).

The ratchet keeps serving the last real price when every connector is down. This module
classifies how old that price is, so consumers can warn instead of presenting it as live:

- ``LIVE``: the last real price is at most ``delayed_after_seconds`` old.
- ``DELAYED``: older than that, but at most ``stale_after_seconds`` (the TTL).
- ``STALE``: older than the TTL, or no real price was ever observed.

The classification is a pure function of (last update, now, policy): the caller injects the
clock, so the same inputs always give the same result.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

DEFAULT_DELAYED_AFTER_SECONDS = 90
DEFAULT_STALE_AFTER_SECONDS = 600


class DataFreshness(StrEnum):
    LIVE = "LIVE"
    DELAYED = "DELAYED"
    STALE = "STALE"


@dataclass(frozen=True, slots=True)
class FreshnessPolicy:
    """Thresholds in seconds: 0 < delayed_after_seconds < stale_after_seconds (the TTL)."""

    delayed_after_seconds: float = DEFAULT_DELAYED_AFTER_SECONDS
    stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS

    def __post_init__(self) -> None:
        for name in ("delayed_after_seconds", "stale_after_seconds"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite number greater than 0, got {value!r}")
        if self.delayed_after_seconds >= self.stale_after_seconds:
            raise ValueError(
                "delayed_after_seconds must be lower than stale_after_seconds, got "
                f"{self.delayed_after_seconds!r} >= {self.stale_after_seconds!r}"
            )


@dataclass(frozen=True, slots=True)
class FreshnessStatus:
    last_real_update_at: datetime | None
    age_seconds: float | None
    data_freshness: DataFreshness
    policy: FreshnessPolicy

    def to_payload(self) -> dict[str, Any]:
        """JSON-ready fields for API responses."""
        return {
            "data_freshness": self.data_freshness.value,
            "last_real_update_at": (
                self.last_real_update_at.isoformat() if self.last_real_update_at else None
            ),
            "stale_after_seconds": self.policy.stale_after_seconds,
            "delayed_after_seconds": self.policy.delayed_after_seconds,
            "age_seconds": self.age_seconds,
        }


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")


def _age_seconds(last_real_update_at: datetime, now: datetime) -> float:
    _require_aware(last_real_update_at, "last_real_update_at")
    _require_aware(now, "now")
    # A timestamp ahead of the reader's clock (skew) counts as just observed.
    return max(0.0, (now - last_real_update_at).total_seconds())


def classify_freshness(
    last_real_update_at: datetime | None, now: datetime, policy: FreshnessPolicy
) -> DataFreshness:
    if last_real_update_at is None:
        _require_aware(now, "now")
        return DataFreshness.STALE
    age = _age_seconds(last_real_update_at, now)
    if age <= policy.delayed_after_seconds:
        return DataFreshness.LIVE
    if age <= policy.stale_after_seconds:
        return DataFreshness.DELAYED
    return DataFreshness.STALE


def freshness_status(
    last_real_update_at: datetime | None, now: datetime, policy: FreshnessPolicy
) -> FreshnessStatus:
    age = None if last_real_update_at is None else _age_seconds(last_real_update_at, now)
    return FreshnessStatus(
        last_real_update_at=last_real_update_at,
        age_seconds=age,
        data_freshness=classify_freshness(last_real_update_at, now, policy),
        policy=policy,
    )
