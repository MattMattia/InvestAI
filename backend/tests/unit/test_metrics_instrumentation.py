"""
Unit Test Suite for InvestAI Telemetry, RED Metrics and Cardinality Defense.
Certified under Module 8.3 (Phase 1) - Chapter 8.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import subprocess
import sys
import textwrap
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app import main as main_module
from app.core.config import settings
from app.core.metrics import (
    HTTP_DURATION_BUCKETS,
    InvestAIMetrics,
    MetricsMiddleware,
    default_metrics,
    normalize_route_path,
)
from app.domain.services import market_data_provider as mdp
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_connector import SecuritySSRFViolationError
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.infrastructure.market_data import ssrf_guard
from app.infrastructure.market_data.http_connector import HttpMarketConnector
from app.main import app
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from prometheus_client import CollectorRegistry, multiprocess
from prometheus_client.parser import text_string_to_metric_families


@pytest.mark.unit
class TestMetricsInstrumentation(unittest.IsolatedAsyncioTestCase):
    """
    Test suite certifying Prometheus RED metrics (Rate, Errors, Duration),
    cardinality defense, async middleware, and scheduler metrics.
    """

    async def test_normalize_route_path_extracts_template_and_blocks_cardinality(self) -> None:
        """
        Verifies that dynamic path variables are normalized to canonical route templates
        and that unmatched/nonexistent routes return 'unmatched_route' to defend against cardinality explosion.
        """
        test_app = FastAPI()

        @test_app.get("/api/v1/portfolios/{portfolio_id}")
        async def get_portfolio(portfolio_id: str) -> dict:
            return {"portfolio_id": portfolio_id}

        @test_app.post("/api/v1/orders")
        async def create_order() -> dict:
            return {"status": "created"}

        # 1. Dynamic portfolio ID in path template
        scope_dynamic = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/portfolios/123e4567-e89b-12d3-a456-426614174000",
            "headers": [],
            "app": test_app,
        }
        req_dynamic = Request(scope_dynamic)
        normalized_dynamic = normalize_route_path(req_dynamic)
        self.assertEqual(normalized_dynamic, "/api/v1/portfolios/{portfolio_id}")

        # 2. Unmatched route (nonexistent URL)
        scope_404 = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/nonexistent/random/123",
            "headers": [],
            "app": test_app,
        }
        req_404 = Request(scope_404)
        normalized_404 = normalize_route_path(req_404)
        self.assertEqual(normalized_404, "unmatched_route")

        # 3. Pre-resolved route in scope (fast-path inspection)
        class DummyRoute:
            path = "/api/v1/custom-resource/{item_id}"

        scope_preresolved = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/custom-resource/999",
            "route": DummyRoute(),
            "app": test_app,
        }
        req_preresolved = Request(scope_preresolved)
        self.assertEqual(
            normalize_route_path(req_preresolved),
            "/api/v1/custom-resource/{item_id}",
        )

    async def test_metrics_middleware_records_http_rate_duration_and_status(self) -> None:
        """
        Simulates successful HTTP requests and verifies exact increment of http_requests_total
        with corresponding method, path, and status code, and latency recorded in histogram.
        """
        custom_registry = CollectorRegistry()
        metrics = InvestAIMetrics(registry=custom_registry)

        test_app = FastAPI()
        test_app.add_middleware(MetricsMiddleware, metrics=metrics)

        @test_app.get("/api/v1/test-rate")
        async def sample_get() -> dict:
            return {"status": "ok"}

        @test_app.post("/api/v1/test-rate")
        async def sample_post() -> JSONResponse:
            return JSONResponse(status_code=201, content={"created": True})

        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://testserver"
        ) as client:
            r1 = await client.get("/api/v1/test-rate")
            self.assertEqual(r1.status_code, 200)

            r2 = await client.post("/api/v1/test-rate")
            self.assertEqual(r2.status_code, 201)

        # Verify rate counter increments
        get_val = custom_registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "path": "/api/v1/test-rate", "status_code": "200"},
        )
        self.assertEqual(get_val, 1.0)

        post_val = custom_registry.get_sample_value(
            "http_requests_total",
            {"method": "POST", "path": "/api/v1/test-rate", "status_code": "201"},
        )
        self.assertEqual(post_val, 1.0)

        # Verify duration histogram observation
        duration_count = custom_registry.get_sample_value(
            "http_request_duration_seconds_count",
            {"method": "GET", "path": "/api/v1/test-rate"},
        )
        self.assertEqual(duration_count, 1.0)

    async def test_metrics_middleware_records_exceptions_counter(self) -> None:
        """
        Simulates an unhandled exception escaping through middleware and verifies
        increment of http_requests_exceptions_total with the exact exception type name.
        """
        custom_registry = CollectorRegistry()
        metrics = InvestAIMetrics(registry=custom_registry)
        middleware = MetricsMiddleware(app=None, metrics=metrics)

        async def faulty_call_next(req: Request) -> Response:
            raise RuntimeError("Database connection suddenly dropped")

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/simulate-crash",
            "headers": [],
        }
        request = Request(scope)

        with self.assertRaises(RuntimeError) as ctx:
            await middleware.dispatch(request, faulty_call_next)

        self.assertIn("Database connection suddenly dropped", str(ctx.exception))

        exc_count = custom_registry.get_sample_value(
            "http_requests_exceptions_total",
            {
                "method": "POST",
                "path": "unmatched_route",
                "exception_type": "RuntimeError",
            },
        )
        self.assertEqual(exc_count, 1.0)

    async def test_metrics_endpoint_returns_prometheus_format_and_content_type(self) -> None:
        """
        Executes GET /metrics against the application and verifies HTTP 200,
        content-type 'text/plain; version=0.0.4; charset=utf-8', and inclusion of core metrics.
        """
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/metrics")
            self.assertEqual(resp.status_code, 200)

            # Content-type header check (canonical prometheus_client.CONTENT_TYPE_LATEST)
            content_type = resp.headers.get("content-type", "")
            self.assertIn("text/plain", content_type)
            self.assertTrue("version=0.0.4" in content_type or "version=1.0.0" in content_type)
            self.assertIn("charset=utf-8", content_type)

            body = resp.text
            self.assertIn("# HELP http_requests_total", body)
            self.assertIn("# TYPE http_requests_total counter", body)
            self.assertIn("# HELP http_request_duration_seconds", body)
            self.assertIn("# TYPE http_request_duration_seconds histogram", body)
            self.assertIn("# HELP http_requests_exceptions_total", body)
            self.assertIn("# HELP scheduler_jobs_total", body)
            self.assertIn("# HELP scheduler_duration_seconds", body)
            self.assertIn("# HELP scheduler_portfolios_processed_total", body)
            self.assertIn("# HELP scheduler_orders_generated_total", body)

    async def test_scheduler_metrics_record_successful_and_failed_job_runs(self) -> None:
        """
        Invokes scheduler metric recording helper methods and certifies accurate
        increments for job status, execution duration, processed portfolios and order tickets.
        """
        custom_registry = CollectorRegistry()
        metrics = InvestAIMetrics(registry=custom_registry)

        # 1. Record completed job and failed job
        metrics.record_scheduler_job(
            status="COMPLETED",
            trigger_type="AUTOMATIC_SCHEDULE",
            duration_seconds=1.25,
        )
        metrics.record_scheduler_job(
            status="FAILED",
            trigger_type="MANUAL_OVERRIDE",
            duration_seconds=0.45,
        )

        # 2. Record portfolios processed
        metrics.record_scheduler_portfolios(status="SUCCESS", count=5)
        metrics.record_scheduler_portfolios(status="FAILED", count=1)
        metrics.record_scheduler_portfolios(status="SKIPPED", count=2)

        # 3. Record generated FSM orders
        metrics.record_scheduler_orders_generated(count=9)

        # Certify job counters
        completed_val = custom_registry.get_sample_value(
            "scheduler_jobs_total",
            {"status": "COMPLETED", "trigger_type": "AUTOMATIC_SCHEDULE"},
        )
        self.assertEqual(completed_val, 1.0)

        failed_val = custom_registry.get_sample_value(
            "scheduler_jobs_total",
            {"status": "FAILED", "trigger_type": "MANUAL_OVERRIDE"},
        )
        self.assertEqual(failed_val, 1.0)

        # Certify job duration histogram observations
        completed_dur_count = custom_registry.get_sample_value(
            "scheduler_duration_seconds_count",
            {"status": "COMPLETED"},
        )
        self.assertEqual(completed_dur_count, 1.0)

        # Certify portfolios processed
        success_ports = custom_registry.get_sample_value(
            "scheduler_portfolios_processed_total",
            {"status": "SUCCESS"},
        )
        self.assertEqual(success_ports, 5.0)

        failed_ports = custom_registry.get_sample_value(
            "scheduler_portfolios_processed_total",
            {"status": "FAILED"},
        )
        self.assertEqual(failed_ports, 1.0)

        skipped_ports = custom_registry.get_sample_value(
            "scheduler_portfolios_processed_total",
            {"status": "SKIPPED"},
        )
        self.assertEqual(skipped_ports, 2.0)

        # Certify orders generated
        orders_val = custom_registry.get_sample_value("scheduler_orders_generated_total")
        self.assertEqual(orders_val, 9.0)

    async def test_histogram_buckets_distribution_and_monotonicity(self) -> None:
        """
        Verifies that duration histogram buckets strictly adhere to the stipulated
        geometric progression and maintain cumulative count monotonicity after observations.
        """
        custom_registry = CollectorRegistry()
        metrics = InvestAIMetrics(registry=custom_registry)

        # 1. Bucket sequence strictly matches stipulated geometric scale
        expected_buckets = HTTP_DURATION_BUCKETS
        histogram_buckets = [
            b for b in metrics.http_request_duration_seconds._upper_bounds if b != float("inf")
        ]
        self.assertEqual(tuple(histogram_buckets), expected_buckets)

        for i in range(len(expected_buckets) - 1):
            self.assertLess(expected_buckets[i], expected_buckets[i + 1])
            self.assertGreater(expected_buckets[i], 0.0)

        # 2. Record diverse durations spanning multiple buckets
        durations = [0.003, 0.007, 0.02, 0.04, 0.09, 0.22, 0.45, 0.85, 2.1, 4.5, 9.0, 15.0]
        for dur in durations:
            metrics.record_http_request(
                method="GET",
                path="/api/v1/latency-test",
                status_code=200,
                duration_seconds=dur,
            )

        # 3. Check cumulative monotonicity across all bucket samples
        bucket_samples = []
        for metric_family in metrics.http_request_duration_seconds.collect():
            for sample in metric_family.samples:
                if (
                    sample.name == "http_request_duration_seconds_bucket"
                    and sample.labels.get("path") == "/api/v1/latency-test"
                ):
                    bucket_samples.append(sample.value)

        self.assertGreater(len(bucket_samples), 0)
        # Check monotonic non-decreasing order: sample[i] <= sample[i+1]
        for i in range(len(bucket_samples) - 1):
            self.assertLessEqual(bucket_samples[i], bucket_samples[i + 1])

        # Final +Inf bucket must equal total observed samples
        self.assertEqual(bucket_samples[-1], float(len(durations)))

    async def test_metrics_registry_thread_safety_under_concurrent_updates(self) -> None:
        """
        Subjects the metrics collector to highly concurrent async tasks (via asyncio.gather)
        and verifies consistency and exactness of final aggregated counters.
        """
        custom_registry = CollectorRegistry()
        metrics = InvestAIMetrics(registry=custom_registry)

        num_workers = 12
        increments_per_worker = 25

        async def concurrent_worker() -> None:
            for _ in range(increments_per_worker):
                metrics.record_http_request(
                    method="POST",
                    path="/api/v1/concurrent-load",
                    status_code=200,
                    duration_seconds=0.012,
                )
                metrics.record_scheduler_orders_generated(count=2)
                await asyncio.sleep(0.0005)

        workers = [concurrent_worker() for _ in range(num_workers)]
        await asyncio.gather(*workers)

        expected_http_count = float(num_workers * increments_per_worker)
        expected_orders_count = float(num_workers * increments_per_worker * 2)

        actual_http = custom_registry.get_sample_value(
            "http_requests_total",
            {"method": "POST", "path": "/api/v1/concurrent-load", "status_code": "200"},
        )
        self.assertEqual(actual_http, expected_http_count)

        actual_orders = custom_registry.get_sample_value("scheduler_orders_generated_total")
        self.assertEqual(actual_orders, expected_orders_count)


def _sample_value_from_payload(
    payload: bytes, metric_name: str, labels: dict[str, str]
) -> float | None:
    for family in text_string_to_metric_families(payload.decode("utf-8")):
        for sample in family.samples:
            if sample.name == metric_name and all(
                sample.labels.get(k) == v for k, v in labels.items()
            ):
                return float(sample.value)
    return None


@pytest.mark.unit
def test_multiprocess_metrics_aggregation_and_mark_process_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two child processes writing to PROMETHEUS_MULTIPROC_DIR aggregate cleanly."""
    backend_dir = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}

    def _run_child(state: str, age_seconds: float, duration: float) -> int:
        script = textwrap.dedent(
            f"""
            import os
            from app.core.metrics import default_metrics

            default_metrics.record_http_request("GET", "/api/v1/portfolios", 200, {duration})
            default_metrics.record_market_freshness("quotes", {state!r}, {age_seconds})
            print(os.getpid())
            """
        )
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            cwd=str(backend_dir),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return int(proc.stdout.strip().splitlines()[-1])

    pid_first = _run_child("LIVE", 5.0, 0.025)
    time.sleep(0.02)
    pid_second = _run_child("STALE", 700.0, 0.05)

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    payload, _ = default_metrics.generate_metrics_payload()

    assert (
        _sample_value_from_payload(
            payload,
            "http_requests_total",
            {"method": "GET", "path": "/api/v1/portfolios", "status_code": "200"},
        )
        == 2.0
    )
    freshness_samples = [
        sample
        for family in text_string_to_metric_families(payload.decode("utf-8"))
        for sample in family.samples
        if sample.name == "market_data_freshness_state" and sample.labels.get("feed") == "quotes"
    ]
    assert len(freshness_samples) == 1
    assert freshness_samples[0].value == 0.0

    # After marking the second worker dead, livemostrecent falls back to the first live worker
    # while cumulative counters remain monotonic.
    multiprocess.mark_process_dead(pid_second, str(tmp_path))
    payload_after_death, _ = default_metrics.generate_metrics_payload()
    assert (
        _sample_value_from_payload(
            payload_after_death,
            "market_data_freshness_state",
            {"feed": "quotes"},
        )
        == 2.0
    )
    assert (
        _sample_value_from_payload(
            payload_after_death,
            "http_requests_total",
            {"method": "GET", "path": "/api/v1/portfolios", "status_code": "200"},
        )
        == 2.0
    )
    multiprocess.mark_process_dead(pid_first, str(tmp_path))


@pytest.mark.unit
async def test_connector_metrics_cardinality_outcome_classifier_and_http_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connector outcome classifier, label cardinality defense, and HttpMarketConnector metrics."""
    from app.domain.services.market_connector import classify_connector_outcome

    # 1. Pure classifier covers every outcome row
    assert classify_connector_outcome(error=SecuritySSRFViolationError("blocked")) == "ssrf_blocked"
    assert classify_connector_outcome(error=httpx.ConnectTimeout("timeout")) == "timeout"
    assert classify_connector_outcome(error=httpx.TimeoutException("timeout")) == "timeout"
    assert classify_connector_outcome(status_code=200, parsed=True) == "success"
    assert classify_connector_outcome(status_code=200, parsed=False) == "parse_error"
    assert classify_connector_outcome(status_code=429) == "rate_limited"
    assert classify_connector_outcome(status_code=404) == "http_error"
    assert classify_connector_outcome(status_code=503) == "http_error"
    assert classify_connector_outcome(error=httpx.ConnectError("refused")) == "other"

    # 2. Isolated registry cardinality defense
    custom_registry = CollectorRegistry()
    metrics = InvestAIMetrics(registry=custom_registry)
    metrics.record_connector_call("history_api", "success", 0.12)
    metrics.record_connector_call("evil_host", "stacktrace_xyz", 0.05)

    assert (
        custom_registry.get_sample_value(
            "market_connector_requests_total",
            {"connector": "history_api", "outcome": "success"},
        )
        == 1.0
    )
    assert (
        custom_registry.get_sample_value(
            "market_connector_requests_total",
            {"connector": "other", "outcome": "other"},
        )
        == 1.0
    )
    assert (
        custom_registry.get_sample_value(
            "market_connector_duration_seconds_count",
            {"connector": "history_api"},
        )
        == 1.0
    )

    # 3. HttpMarketConnector records each attempt (two 429s + one 200) and SSRF blocks
    def _count(outcome: str) -> float:
        return (
            default_metrics.registry.get_sample_value(
                "market_connector_requests_total",
                {"connector": "history_api", "outcome": outcome},
            )
            or 0.0
        )

    before_rate_limited = _count("rate_limited")
    before_success = _count("success")
    before_ssrf = _count("ssrf_blocked")

    dns_state = {"ips": ["93.184.216.34"]}
    attempts = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(429, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "ticker": "GGAL",
                "price": "5100.0",
                "timestamp": "2026-12-11T12:00:00Z",
            },
        )

    connector = HttpMarketConnector(
        base_url="https://api.marketprovider.com",
        max_retries=3,
        backoff_factor=0.0,
        dns_resolver=lambda _host: dns_state["ips"],
        transport=httpx.MockTransport(_handler),
    )
    try:
        quote = await connector.get_quote("GGAL")
        assert quote.ticker == "GGAL"
        assert _count("rate_limited") - before_rate_limited == 2.0
        assert _count("success") - before_success == 1.0

        # Next call triggers SSRF block at _execute_request validation
        dns_state["ips"] = ["127.0.0.1"]
        with pytest.raises(SecuritySSRFViolationError):
            await connector.get_quote("GGAL")
        assert _count("ssrf_blocked") - before_ssrf == 1.0
    finally:
        await connector.aclose()


@pytest.mark.unit
def test_record_market_freshness_maps_states_and_none_age() -> None:
    """record_market_freshness maps LIVE/DELAYED/STALE, normalizes feed, and uses -1 for None."""
    custom_registry = CollectorRegistry()
    metrics = InvestAIMetrics(registry=custom_registry)

    metrics.record_market_freshness("quotes", "LIVE", 12.5)
    assert (
        custom_registry.get_sample_value("market_data_freshness_state", {"feed": "quotes"}) == 2.0
    )
    assert (
        custom_registry.get_sample_value("market_data_freshness_age_seconds", {"feed": "quotes"})
        == 12.5
    )

    metrics.record_market_freshness("quotes", "DELAYED", 120.0)
    assert (
        custom_registry.get_sample_value("market_data_freshness_state", {"feed": "quotes"}) == 1.0
    )

    metrics.record_market_freshness("fx", "STALE", None)
    assert custom_registry.get_sample_value("market_data_freshness_state", {"feed": "fx"}) == 0.0
    assert (
        custom_registry.get_sample_value("market_data_freshness_age_seconds", {"feed": "fx"})
        == -1.0
    )

    metrics.record_market_freshness("crypto", "UNKNOWN_STATE", 5.0)
    assert custom_registry.get_sample_value("market_data_freshness_state", {"feed": "other"}) == 0.0


@pytest.mark.unit
async def test_public_market_provider_emits_connector_attempts_without_mutable_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_sync_cycle passes on_connector_attempt down without storing mutable class state."""
    assert not any(
        "connector_attempt" in name.lower() or "connector_sink" in name.lower()
        for name in vars(PublicMarket10YProvider)
    )

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self) -> Any:
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    routes: dict[str, _FakeResp | BaseException] = {}

    class _FakeClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def get(self, url: str, **_kwargs: Any) -> _FakeResp:
            for fragment, outcome in routes.items():
                if fragment in url:
                    if isinstance(outcome, BaseException):
                        raise outcome
                    return outcome
            raise httpx.ConnectTimeout("simulated timeout")

    async def _allow_ssrf(url: str) -> str:
        return url

    monkeypatch.setattr(mdp, "ssrf_checked_url", _allow_ssrf)
    monkeypatch.setattr(mdp.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(PublicMarket10YProvider, "PREWARM_TICKERS", ())
    monkeypatch.setattr(
        mdp,
        "BYMA_CURATED_UNIVERSE_CATALOG",
        [
            {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "NVDA.BA",
                "target_price": 1000.0,
            }
        ],
    )
    monkeypatch.setattr(
        mdp,
        "BYMA_CURATED_UNIVERSE_MAP",
        {
            "NVDA": {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "NVDA.BA",
                "target_price": 1000.0,
            }
        },
    )
    monkeypatch.setattr(PublicMarket10YProvider, "_LIVE_STATE", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_BARS_CACHE", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_LAST_EXTERNAL_SYNC", 0.0)
    monkeypatch.setattr(PublicMarket10YProvider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", lambda url, **_k: url)

    routes["dolarapi.com"] = _FakeResp(503, [])
    routes["NVDA.BA"] = _FakeResp(200, json.JSONDecodeError("bad", "{", 0))
    routes["quote/NVDA:BCBA"] = _FakeResp(429, text="")

    observed: list[tuple[str, str, float]] = []

    def _sink(connector: str, outcome: str, duration: float) -> None:
        observed.append((connector, outcome, duration))

    await PublicMarket10YProvider.run_sync_cycle(force_quotes=True, on_connector_attempt=_sink)

    assert ("dolarapi", "http_error") in [(c, o) for c, o, _ in observed]
    assert ("yahoo", "parse_error") in [(c, o) for c, o, _ in observed]
    assert ("google", "rate_limited") in [(c, o) for c, o, _ in observed]
    assert all(duration >= 0.0 for _, _, duration in observed)

    # Sink exceptions never abort the sync cycle
    routes["dolarapi.com"] = _FakeResp(
        200,
        [{"casa": "contadoconliqui", "venta": 1700.0}, {"casa": "bolsa", "venta": 1600.0}],
    )
    routes["NVDA.BA"] = httpx.ConnectTimeout("timeout")
    routes["quote/NVDA:BCBA"] = _FakeResp(200, text='NVDA <div data-last-price="12200.0">')

    def _broken_sink(_connector: str, _outcome: str, _duration: float) -> None:
        raise RuntimeError("metrics sink failure")

    await PublicMarket10YProvider.run_sync_cycle(
        force_quotes=True, on_connector_attempt=_broken_sink
    )


@pytest.mark.unit
async def test_metrics_endpoint_uses_constant_time_token_and_exports_market_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /metrics enforces METRICS_SCRAPE_TOKEN via hmac.compare_digest and exports market_*."""
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(settings, "METRICS_SCRAPE_TOKEN", "prod-scrape-secret")
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", lambda: now)
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "FRESHNESS_POLICY",
        FreshnessPolicy(delayed_after_seconds=90, stale_after_seconds=600),
    )
    monkeypatch.setattr(
        PublicMarket10YProvider, "_LAST_REAL_UPDATE_AT", now - timedelta(seconds=30)
    )
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)

    compare_calls: list[tuple[bytes, bytes]] = []
    real_compare = hmac.compare_digest

    def _spy_compare(a: Any, b: Any) -> bool:
        compare_calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(main_module.hmac, "compare_digest", _spy_compare)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        denied = await client.get("/metrics", headers={"Authorization": "Bearer wrong-token"})
        assert denied.status_code == 401

        allowed = await client.get(
            "/metrics", headers={"Authorization": "Bearer prod-scrape-secret"}
        )
        assert allowed.status_code == 200

    assert len(compare_calls) == 2
    body = allowed.text
    for family in (
        "market_data_freshness_state",
        "market_data_freshness_age_seconds",
        "market_connector_requests_total",
        "market_connector_duration_seconds",
    ):
        assert f"# HELP {family}" in body

    assert 'market_data_freshness_state{feed="quotes"} 2.0' in body
    assert 'market_data_freshness_age_seconds{feed="quotes"} 30.0' in body
    assert 'market_data_freshness_state{feed="fx"} 0.0' in body
    assert 'market_data_freshness_age_seconds{feed="fx"} -1.0' in body


@pytest.mark.unit
@pytest.mark.asyncio
async def test_normalize_route_path_preserves_nested_include_router_prefix() -> None:
    custom_registry = CollectorRegistry()
    metrics = InvestAIMetrics(registry=custom_registry)

    nested = FastAPI()
    nested.add_middleware(MetricsMiddleware, metrics=metrics)
    v1_router = APIRouter()
    portfolios_router = APIRouter()

    @portfolios_router.get("/{portfolio_id}")
    async def read_portfolio(portfolio_id: str) -> dict[str, str]:
        return {"portfolio_id": portfolio_id}

    v1_router.include_router(portfolios_router, prefix="/portfolios")
    nested.include_router(v1_router, prefix="/api/v1")

    scope_before = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/portfolios/abc-123",
        "headers": [],
        "app": nested,
    }
    assert normalize_route_path(Request(scope_before)) == "/api/v1/portfolios/{portfolio_id}"

    async with AsyncClient(transport=ASGITransport(app=nested), base_url="http://test") as client:
        resp = await client.get("/api/v1/portfolios/abc-123")
        assert resp.status_code == 200

    assert (
        custom_registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "path": "/api/v1/portfolios/{portfolio_id}", "status_code": "200"},
        )
        == 1.0
    )
