"""Pure parts of the versioned ``/ws/market`` load test runner (L-06, T-1.2.7)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from scripts.ws_load_test import (
    EXIT_FAIL,
    EXIT_INVALID,
    EXIT_PASS,
    LoadResult,
    evaluate,
    percentile,
)

pytestmark = pytest.mark.unit

PASSING = LoadResult(
    clients_requested=100,
    clients_connected=100,
    unexpected_disconnects=0,
    delivered=6000,
    expected=6000,
    latencies_ms=[5.0] * 6000,
    loop_lag_p95_ms=1.0,
    rss_baseline_mib=80.0,
    rss_1_mib=95.0,
    rss_2_mib=95.5,
    rss_3_mib=95.8,
    leaked_registrations=0,
    limit_check_code=4429,
    workers=1,
)


class TestPercentile:
    def test_nearest_rank(self) -> None:
        values = [float(v) for v in range(1, 101)]

        assert percentile(values, 50) == 50.0
        assert percentile(values, 95) == 95.0
        assert percentile(values, 99) == 99.0
        assert percentile(values, 100) == 100.0

    def test_order_does_not_matter(self) -> None:
        assert percentile([30.0, 10.0, 20.0], 50) == 20.0

    def test_empty_sample_has_no_percentile(self) -> None:
        assert percentile([], 95) is None


class TestEvaluate:
    def test_passing_run(self) -> None:
        assert evaluate(PASSING) == (EXIT_PASS, [])

    def test_client_loop_lag_makes_the_run_invalid_even_if_latency_fails(self) -> None:
        result = replace(PASSING, loop_lag_p95_ms=5.1, latencies_ms=[80.0] * 6000)

        code, reasons = evaluate(result)

        assert code == EXIT_INVALID
        assert any("loop lag" in reason for reason in reasons)

    @pytest.mark.parametrize(
        ("change", "fragment"),
        [
            ({"latencies_ms": [10.0] * 5000 + [50.0] * 1000}, "p95"),
            ({"delivered": 5999}, "delivered"),
            ({"clients_connected": 99}, "connected"),
            ({"unexpected_disconnects": 1}, "disconnect"),
            ({"rss_2_mib": 97.1}, "rss"),
            ({"rss_3_mib": 97.6}, "rss"),
            ({"leaked_registrations": 1}, "registrations"),
            ({"limit_check_code": 1000}, "4429"),
        ],
    )
    def test_each_criterion_fails_the_run(self, change: dict[str, object], fragment: str) -> None:
        code, reasons = evaluate(replace(PASSING, **change))  # type: ignore[arg-type]

        assert code == EXIT_FAIL
        assert any(fragment in reason for reason in reasons), reasons

    def test_rss_growth_over_the_baseline_is_reported_without_a_threshold(self) -> None:
        assert evaluate(replace(PASSING, rss_1_mib=150.0, rss_2_mib=150.5, rss_3_mib=150.9)) == (
            EXIT_PASS,
            [],
        )

    def test_rss_budget_scales_with_the_worker_count(self) -> None:
        # Each worker is an independent heap; the RSS is summed over all of them.
        two_workers = replace(PASSING, workers=2, rss_1_mib=190.0, rss_2_mib=193.5, rss_3_mib=196.9)
        assert evaluate(two_workers) == (EXIT_PASS, [])

        code, reasons = evaluate(replace(two_workers, rss_3_mib=197.6))
        assert code == EXIT_FAIL
        assert any("rss" in reason for reason in reasons)
