"""
Typed codec for the shared market state in Redis (L-05, T-1.2.5).

Round-trips Decimal, float and timezone-aware datetime exactly, rejects NaN/Infinity and naive
datetimes, and turns any unreadable document (unknown version, wrong kind, corrupt JSON,
failed validation) into a cache miss instead of an exception.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from app.domain.ports.market_state_store import BarsEntry, MarketSnapshot
from app.infrastructure.cache import codec
from app.infrastructure.cache.codec import CodecError

pytestmark = pytest.mark.unit

ART = timezone(timedelta(hours=-3))


def _snapshot(**overrides: object) -> MarketSnapshot:
    fields: dict[str, object] = {
        "generated_at": datetime(2026, 12, 18, 15, 0, 0, 123456, tzinfo=UTC),
        "last_external_sync_at": datetime(2026, 12, 18, 14, 59, 30, tzinfo=UTC),
        "real_prices": {
            "GGAL": {
                "price": 7123.45,
                "previous_close": 7000.1,
                "source": "YAHOO_LIVE",
                "observed_at": "2026-12-18T14:59:30+00:00",
            }
        },
        "quotes": {
            "GGAL": {
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": 7123.45,
                "open_price": 7050.0,
                "previous_close": 7000.1,
            }
        },
        "session_open": {"GGAL": 7050.0},
        "fx": (1668.8, 1581.1),
        "fx_last_update_at": datetime(2026, 12, 18, 14, 59, 30, tzinfo=UTC),
        "last_real_update_at": datetime(2026, 12, 18, 14, 59, 30, tzinfo=UTC),
    }
    fields.update(overrides)
    return MarketSnapshot(**fields)  # type: ignore[arg-type]


class TestScalarRoundTrip:
    def test_decimal_round_trips_exactly(self) -> None:
        value = Decimal("12345.67890123")
        raw = codec.encode_value({"amount": value})
        assert codec.decode_value(raw) == {"amount": value}
        assert isinstance(codec.decode_value(raw)["amount"], Decimal)

    def test_float_round_trips_exactly_and_stays_float(self) -> None:
        value = 0.1 + 0.2
        decoded = codec.decode_value(codec.encode_value({"x": value}))
        assert decoded["x"] == value
        assert type(decoded["x"]) is float

    def test_aware_datetime_is_normalized_to_utc(self) -> None:
        moment = datetime(2026, 12, 18, 12, 0, tzinfo=ART)
        decoded = codec.decode_value(codec.encode_value({"t": moment}))
        assert decoded["t"] == moment
        assert decoded["t"].utcoffset() == timedelta(0)

    @pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity")])
    def test_non_finite_decimal_is_rejected(self, bad: Decimal) -> None:
        with pytest.raises(CodecError):
            codec.encode_value({"x": bad})

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_float_is_rejected(self, bad: float) -> None:
        with pytest.raises(CodecError):
            codec.encode_value({"x": bad})

    def test_naive_datetime_is_rejected_on_encode(self) -> None:
        with pytest.raises(CodecError):
            codec.encode_value({"t": datetime(2026, 12, 18, 12, 0)})  # noqa: DTZ001

    def test_naive_datetime_is_rejected_on_decode(self) -> None:
        raw = json.dumps({"t": {"$dt": "2026-12-18T12:00:00"}})
        with pytest.raises(CodecError):
            codec.decode_value(raw)

    def test_nan_literal_in_json_is_rejected_on_decode(self) -> None:
        with pytest.raises(CodecError):
            codec.decode_value('{"x": NaN}')


class TestSnapshotEnvelope:
    def test_snapshot_round_trips(self) -> None:
        snapshot = _snapshot()
        assert codec.decode_snapshot(codec.encode_snapshot(snapshot)) == snapshot

    def test_envelope_carries_version_and_kind(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        assert envelope["v"] == 1
        assert envelope["kind"] == "market_snapshot"

    def test_optional_timestamps_may_be_missing(self) -> None:
        snapshot = _snapshot(
            last_external_sync_at=None, fx_last_update_at=None, last_real_update_at=None
        )
        assert codec.decode_snapshot(codec.encode_snapshot(snapshot)) == snapshot

    def test_unknown_version_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["v"] = 2
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_wrong_kind_is_a_miss(self) -> None:
        bars = BarsEntry(fetched_at=datetime.now(UTC), bars=[])
        assert codec.decode_snapshot(codec.encode_bars(bars)) is None

    @pytest.mark.parametrize("raw", ["", "{", "null", "[]", '"text"', b"\xff\xfe"])
    def test_corrupt_payload_is_a_miss(self, raw: str | bytes) -> None:
        assert codec.decode_snapshot(raw) is None

    def test_missing_required_field_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        del envelope["data"]["real_prices"]
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_wrong_price_type_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["data"]["real_prices"]["GGAL"]["price"] = "7123.45"
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_boolean_is_not_accepted_as_a_price(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["data"]["quotes"]["GGAL"]["base_price"] = True
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_naive_observed_at_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["data"]["real_prices"]["GGAL"]["observed_at"] = "2026-12-18T14:59:30"
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_non_positive_fx_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["data"]["fx"]["ccl"] = 0
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_snapshot_with_nan_price_cannot_be_encoded(self) -> None:
        snapshot = _snapshot(
            real_prices={
                "GGAL": {
                    "price": float("nan"),
                    "previous_close": 1.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": "2026-12-18T14:59:30+00:00",
                }
            }
        )
        with pytest.raises(CodecError):
            codec.encode_snapshot(snapshot)

    def test_snapshot_v1_round_trips_l09_optional_fields(self) -> None:
        snapshot = _snapshot(
            real_prices={
                "AAPL": {
                    "price": 20000.0,
                    "previous_close": 19800.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": "2026-12-18T21:25:00+00:00",
                    "market_time": "2026-12-18T20:59:00+00:00",
                    "session_date": "2026-12-18",
                }
            },
            quotes={
                "AAPL": {
                    "name": "Apple Inc.",
                    "asset_type": "CEDEAR",
                    "currency": "ARS",
                    "base_price": 20000.0,
                    "open_price": 19900.0,
                    "previous_close": 19800.0,
                    "high_price": 20150.0,
                    "low_price": 19850.0,
                    "volume_shares": 520000,
                }
            },
            us_prices={
                "AAPL": {
                    "price": 230.25,
                    "market_time": "2026-12-18T21:30:00+00:00",
                    "observed_at": "2026-12-18T21:31:00+00:00",
                    "session": "POST_MARKET",
                    "source": "YAHOO_US_LIVE",
                }
            },
        )
        raw = codec.encode_snapshot(snapshot)
        envelope = json.loads(raw)
        assert envelope["v"] == 1
        assert codec.SCHEMA_VERSION == 1
        decoded = codec.decode_snapshot(raw)
        assert decoded == snapshot
        assert decoded is not None
        assert decoded.real_prices["AAPL"]["session_date"] == "2026-12-18"
        assert decoded.quotes["AAPL"]["high_price"] == 20150.0
        assert decoded.quotes["AAPL"]["low_price"] == 19850.0
        assert decoded.quotes["AAPL"]["volume_shares"] == 520000
        assert decoded.us_prices["AAPL"]["price"] == 230.25

    def test_new_decoder_reads_legacy_v1_snapshot_with_safe_defaults(self) -> None:
        legacy_payload = json.dumps(
            {
                "v": 1,
                "kind": "market_snapshot",
                "data": {
                    "generated_at": {"$dt": "2026-12-18T15:00:00+00:00"},
                    "last_external_sync_at": {"$dt": "2026-12-18T14:59:30+00:00"},
                    "real_prices": {
                        "GGAL": {
                            "price": 7123.45,
                            "previous_close": 7000.1,
                            "source": "YAHOO_LIVE",
                            "observed_at": "2026-12-18T14:59:30+00:00",
                        }
                    },
                    "quotes": {
                        "GGAL": {
                            "name": "Grupo Galicia",
                            "asset_type": "STOCK",
                            "currency": "ARS",
                            "base_price": 7123.45,
                            "open_price": 7050.0,
                            "previous_close": 7000.1,
                        }
                    },
                    "session_open": {"GGAL": 7050.0},
                    "fx": {"ccl": 1668.8, "mep": 1581.1},
                    "fx_last_update_at": {"$dt": "2026-12-18T14:59:30+00:00"},
                    "last_real_update_at": {"$dt": "2026-12-18T14:59:30+00:00"},
                },
            }
        )
        decoded = codec.decode_snapshot(legacy_payload)
        assert decoded is not None
        assert decoded.us_prices == {}
        assert decoded.quotes["GGAL"]["base_price"] == 7123.45
        assert "high_price" not in decoded.quotes["GGAL"]
        assert "volume_shares" not in decoded.quotes["GGAL"]
        assert "session_date" not in decoded.real_prices["GGAL"]

    def test_invalid_us_price_entry_is_discarded_alone(self) -> None:
        snapshot = _snapshot(
            us_prices={
                "AAPL": {
                    "price": 230.0,
                    "market_time": "2026-12-18T21:30:00+00:00",
                    "observed_at": "2026-12-18T21:31:00+00:00",
                    "session": "POST_MARKET",
                    "source": "YAHOO_US_LIVE",
                }
            }
        )
        envelope = json.loads(codec.encode_snapshot(snapshot))
        envelope["data"]["us_prices"]["BAD_PRICE"] = {
            "price": -10.0,
            "market_time": "2026-12-18T21:30:00+00:00",
            "observed_at": "2026-12-18T21:31:00+00:00",
            "session": "POST_MARKET",
            "source": "YAHOO_US_LIVE",
        }
        envelope["data"]["us_prices"]["BAD_TIME"] = {
            "price": 100.0,
            "market_time": "2026-12-18T21:30:00",
            "observed_at": "2026-12-18T21:31:00+00:00",
            "session": "POST_MARKET",
            "source": "YAHOO_US_LIVE",
        }
        envelope["data"]["us_prices"]["BAD_SESSION"] = {
            "price": 100.0,
            "market_time": "2026-12-18T21:30:00+00:00",
            "observed_at": "2026-12-18T21:31:00+00:00",
            "session": "OVERNIGHT",
            "source": "YAHOO_US_LIVE",
        }

        decoded = codec.decode_snapshot(json.dumps(envelope))
        assert decoded is not None
        assert set(decoded.us_prices.keys()) == {"AAPL"}
        assert decoded.us_prices["AAPL"]["price"] == 230.0
        assert decoded.real_prices["GGAL"]["price"] == 7123.45

    def test_invalid_session_date_in_real_price_is_a_miss(self) -> None:
        envelope = json.loads(codec.encode_snapshot(_snapshot()))
        envelope["data"]["real_prices"]["GGAL"]["session_date"] = "2026-12-18T14:59:30+00:00"
        assert codec.decode_snapshot(json.dumps(envelope)) is None

    def test_legacy_26249a1_decoder_reads_new_v1_snapshot(self) -> None:
        """Exact decoding rules of commit 26249a1 ignore new optional fields in v=1 snapshots."""
        snapshot = _snapshot(
            real_prices={
                "AAPL": {
                    "price": 20000.0,
                    "previous_close": 19800.0,
                    "source": "YAHOO_LIVE",
                    "observed_at": "2026-12-18T21:25:00+00:00",
                    "market_time": "2026-12-18T20:59:00+00:00",
                    "session_date": "2026-12-18",
                }
            },
            quotes={
                "AAPL": {
                    "name": "Apple Inc.",
                    "asset_type": "CEDEAR",
                    "currency": "ARS",
                    "base_price": 20000.0,
                    "open_price": 19900.0,
                    "previous_close": 19800.0,
                    "high_price": 20150.0,
                    "low_price": 19850.0,
                    "volume_shares": 520000,
                }
            },
            us_prices={
                "AAPL": {
                    "price": 230.0,
                    "market_time": "2026-12-18T21:30:00+00:00",
                    "observed_at": "2026-12-18T21:31:00+00:00",
                    "session": "POST_MARKET",
                    "source": "YAHOO_US_LIVE",
                }
            },
        )
        raw = codec.encode_snapshot(snapshot)
        envelope = codec.decode_value(raw)
        assert envelope["v"] == 1
        assert envelope["kind"] == "market_snapshot"
        data = envelope["data"]
        # Replicate commit 26249a1 _snapshot_from field checks (no us_prices/session_date/high/low/vol)
        assert isinstance(data["generated_at"], datetime)
        assert data["real_prices"]["AAPL"]["price"] == 20000.0
        assert data["quotes"]["AAPL"]["base_price"] == 20000.0
        assert data["fx"]["ccl"] == 1668.8


class TestBarsEnvelope:
    def test_bars_round_trip(self) -> None:
        entry = BarsEntry(
            fetched_at=datetime(2026, 12, 18, 15, 0, tzinfo=UTC),
            bars=[
                {
                    "timestamp": "2026-12-18T10:30:00-03:00",
                    "open": 100.5,
                    "high": 101.0,
                    "low": 99.75,
                    "close": 100.25,
                    "volume": 1200,
                    "vwap": 100.38,
                    "is_market_open": True,
                }
            ],
        )
        assert codec.decode_bars(codec.encode_bars(entry)) == entry

    def test_bar_without_close_is_a_miss(self) -> None:
        entry = BarsEntry(
            fetched_at=datetime(2026, 12, 18, 15, 0, tzinfo=UTC),
            bars=[{"timestamp": "2026-12-18T10:30:00-03:00", "close": 1.0}],
        )
        envelope = json.loads(codec.encode_bars(entry))
        del envelope["data"]["bars"][0]["close"]
        assert codec.decode_bars(json.dumps(envelope)) is None
