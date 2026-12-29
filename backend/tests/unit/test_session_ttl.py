"""
Unit and property-based tests for session-aware TTL and removal of micro-ticks (L-08, T-2.1.3).

Covers all verification cases, DST boundaries, concurrent deduplication, follower
recalculation, leader takeover, seed invariants, WS hub heartbeat, and Hypothesis
properties from docs/designs/L-08/02-ttl-y-ticks.md.
"""

from __future__ import annotations

import ast
import asyncio
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import fakeredis
import httpx
import pytest
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services import market_data_provider as mdp
from app.domain.services.data_freshness import DataFreshness
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.domain.services.market_history_service import MarketHistoryService
from app.domain.services.session_manager import (
    MarketCalendarId,
    MultiCalendarSessionManager,
    SessionInfo,
    SessionState,
)
from app.domain.services.session_ttl import (
    FAILED_DOWNLOAD_RETRY_SECONDS,
    bounded_storage_ttl,
    effective_retry_wait,
    intraday_1d_ttl_for_state,
    quote_cache_ttl_for_state,
    quote_ttl_for_state,
)
from app.infrastructure.cache.redis_market_state import RedisMarketStateStore
from app.infrastructure.market_data import ssrf_guard
from app.infrastructure.market_data.quote_cache import InMemoryQuoteCache
from app.infrastructure.realtime.ws_market_hub import MarketWebSocketHub
from app.schemas.market_data import MarketQuoteDTO
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

pytestmark = pytest.mark.unit

ART = ZoneInfo("America/Argentina/Buenos_Aires")
ET = ZoneInfo("America/New_York")


class FakeClock:
    """Deterministic timezone-aware clock supporting instant jump and advance."""

    def __init__(self, start: datetime) -> None:
        self.now = start.astimezone(UTC)

    def __call__(self) -> datetime:
        return self.now

    def set(self, moment: datetime) -> None:
        self.now = moment.astimezone(UTC)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeMonotonic:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class CountingFakeHttp:
    """Counts outbound GET calls by Yahoo symbol / host and never hits the network."""

    def __init__(self) -> None:
        self.routes: dict[str, FakeResponse | Exception] = {}
        self.calls_by_symbol: dict[str, int] = defaultdict(int)
        self.fx_calls = 0
        self.client_creations = 0
        self.requested: list[str] = []
        self.gate: asyncio.Event | None = None
        self.started_first_get: asyncio.Event | None = None

    def client_factory(self, *_args: Any, **_kwargs: Any) -> CountingFakeHttp:
        self.client_creations += 1
        return self

    async def __aenter__(self) -> CountingFakeHttp:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    def reset_counts(self) -> None:
        self.calls_by_symbol.clear()
        self.fx_calls = 0
        self.client_creations = 0
        self.requested.clear()

    async def get(self, url: str, **_kwargs: Any) -> FakeResponse:
        self.requested.append(url)
        if "dolarapi.com" in url:
            self.fx_calls += 1
        elif "/chart/" in url:
            sym = url.split("/chart/", 1)[1].split("?", 1)[0]
            self.calls_by_symbol[sym] += 1
        elif "/quote/" in url:
            sym = url.split("/quote/", 1)[1].split(":", 1)[0]
            self.calls_by_symbol[f"GF:{sym}"] += 1

        if self.started_first_get is not None:
            self.started_first_get.set()
        if self.gate is not None:
            await self.gate.wait()

        for fragment, response in self.routes.items():
            if fragment in url:
                if isinstance(response, Exception):
                    raise response
                return response
        raise httpx.ConnectTimeout("simulated timeout")


def _daily_payload(
    moment: datetime,
    price: float,
    day_open: float | None = None,
    previous_close: float | None = None,
) -> dict[str, Any]:
    op = day_open if day_open is not None else price
    prev = previous_close if previous_close is not None else price
    ts = int(moment.timestamp())
    return {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": price, "chartPreviousClose": prev},
                    "timestamp": [ts - 86400, ts],
                    "indicators": {"quote": [{"open": [prev, op], "close": [prev, price]}]},
                }
            ]
        }
    }


def _intraday_payload(day_start: datetime, day_open: float, closes: list[float]) -> dict[str, Any]:
    first_ts = int(day_start.timestamp())
    timestamps = [first_ts + i * 300 for i in range(len(closes))]
    opens = [day_open] + closes[:-1]
    return {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketOpen": day_open},
                    "timestamp": timestamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": opens,
                                "high": [
                                    max(o, c) + 1.0 for o, c in zip(opens, closes, strict=True)
                                ],
                                "low": [
                                    min(o, c) - 1.0 for o, c in zip(opens, closes, strict=True)
                                ],
                                "close": closes,
                                "volume": [1000] * len(closes),
                            }
                        ]
                    },
                }
            ]
        }
    }


def _dolarapi_payload(ccl: float = 1700.0, mep: float = 1600.0) -> FakeResponse:
    return FakeResponse(
        200,
        [
            {"casa": "contadoconliqui", "venta": ccl},
            {"casa": "bolsa", "venta": mep},
        ],
    )


def _snapshot(
    price: float,
    generated_at: datetime,
    *,
    observed_at: datetime | None = None,
    open_price: float = 6950.0,
    previous_close: float = 6900.0,
    fx: tuple[float, float] = (1700.5, 1650.25),
    fx_last_update_at: datetime | None = None,
    last_external_sync_at: datetime | None = None,
) -> MarketSnapshot:
    obs = observed_at if observed_at is not None else generated_at
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=(
            last_external_sync_at if last_external_sync_at is not None else generated_at
        ),
        real_prices={
            "GGAL": {
                "price": price,
                "previous_close": previous_close,
                "source": "YAHOO_LIVE",
                "observed_at": obs.isoformat(),
            }
        },
        quotes={
            "GGAL": {
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": price,
                "open_price": open_price,
                "previous_close": previous_close,
            }
        },
        session_open={"GGAL": open_price},
        fx=fx,
        fx_last_update_at=fx_last_update_at if fx_last_update_at is not None else obs,
        last_real_update_at=obs,
    )


@pytest.fixture
def provider_env(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FakeClock, CountingFakeHttp]:
    start = datetime(2026, 11, 17, 17, 15, tzinfo=ART)
    clock = FakeClock(start)
    http = CountingFakeHttp()
    monkeypatch.setattr(mdp.httpx, "AsyncClient", http.client_factory)
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", lambda url, **_k: url)
    monkeypatch.setattr(Provider, "_CLOCK", clock)
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_EXTERNAL_SYNC", 0.0)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_FRESHNESS", None)
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_FX_STATE", (1668.8, 1581.1))
    monkeypatch.setattr(Provider, "_STATE_STORE", None)
    monkeypatch.setattr(Provider, "_COORDINATOR", None)
    monkeypatch.setattr(Provider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(Provider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(
        Provider, "_BARS_TTL_SECONDS", {"1D": 20.0, "1W": 120.0, "1M": 600.0, "1Y": 600.0}
    )
    monkeypatch.setattr(Provider, "_semaphore", asyncio.Semaphore(8))
    return clock, http


def _set_universe(
    monkeypatch: pytest.MonkeyPatch,
    items: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_CATALOG", items)
    monkeypatch.setattr(
        mdp, "BYMA_CURATED_UNIVERSE_MAP", {item["ticker"]: dict(item) for item in items}
    )


# ---------------------------------------------------------------------------
# 1. Pure session_ttl.py contract & import purity
# ---------------------------------------------------------------------------


def test_session_ttl_has_no_forbidden_imports() -> None:
    forbidden = {
        "fastapi",
        "starlette",
        "sqlalchemy",
        "redis",
        "httpx",
        "requests",
        "aiohttp",
        "urllib3",
        "pydantic",
        "market_data_provider",
    }
    services_dir = Path(__file__).resolve().parents[2] / "app" / "domain" / "services"
    path = services_dir / "session_ttl.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not (set(alias.name.split(".")) & forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not (set(node.module.split(".")) & forbidden)

    probe = f"""
import importlib.util, sys, types
for pkg in ("app", "app.domain", "app.domain.services"):
    m = types.ModuleType(pkg)
    m.__path__ = []
    sys.modules[pkg] = m

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

load("app.domain.services.market_calendars_data", {str(services_dir / "market_calendars_data.py")!r})
load("app.domain.services.session_manager", {str(services_dir / "session_manager.py")!r})
load("app.domain.services.session_ttl", {str(path)!r})
print("\\n".join(sorted(sys.modules.keys())))
"""
    proc = subprocess.run(  # noqa: S603  # static probe with current interpreter
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    for mod in proc.stdout.splitlines():
        assert not (set(mod.split(".")) & forbidden), f"Indirect forbidden import: {mod}"


@pytest.mark.parametrize(
    ("state", "expected_quote", "expected_cache", "expected_1d"),
    [
        (SessionState.CORE, 45.0, 30.0, 20.0),
        (SessionState.CONTINUOUS_24X7, 45.0, 30.0, 20.0),
        (SessionState.PRE_MARKET, 60.0, 60.0, 60.0),
        (SessionState.POST_MARKET, 60.0, 60.0, 60.0),
        (SessionState.OVERNIGHT, 120.0, 120.0, 120.0),
        (SessionState.MAINTENANCE, 300.0, 300.0, 300.0),
        (SessionState.CLOSED, 300.0, 300.0, 300.0),
    ],
)
def test_session_ttl_table_values(
    state: SessionState,
    expected_quote: float,
    expected_cache: float,
    expected_1d: float,
) -> None:
    assert quote_ttl_for_state(state) == expected_quote
    assert quote_cache_ttl_for_state(state) == expected_cache
    assert intraday_1d_ttl_for_state(state) == expected_1d
    assert effective_retry_wait(state, ok=True) == expected_quote
    assert effective_retry_wait(state, ok=False) == min(
        expected_quote, FAILED_DOWNLOAD_RETRY_SECONDS
    )


def test_bounded_storage_ttl_clamps_to_next_transition_and_minimum_one_second() -> None:
    now = datetime(2026, 11, 17, 10, 29, 30, tzinfo=ART)
    sess_30s = SessionInfo(
        calendar=MarketCalendarId.BYMA_EQUITY,
        state=SessionState.CLOSED,
        is_trading_active=False,
        expects_new_prices=False,
        next_transition_at=datetime(2026, 11, 17, 10, 30, 0, tzinfo=ART).astimezone(UTC),
        next_state=SessionState.CORE,
        session_open_local="10:30",
        session_close_local="18:00",
        calendar_data_complete=True,
    )
    assert bounded_storage_ttl(300.0, sess_30s, now) == 30.0

    # Sub-second remaining time floors at 1.0 s
    assert bounded_storage_ttl(300.0, sess_30s, now + timedelta(seconds=29.7)) == 1.0

    # Continuous 24/7 (next_transition_at is None) returns state_ttl (at least 1.0)
    crypto_sess = SessionInfo(
        calendar=MarketCalendarId.CRYPTO_24X7,
        state=SessionState.CONTINUOUS_24X7,
        is_trading_active=True,
        expects_new_prices=True,
        next_transition_at=None,
        next_state=None,
        session_open_local=None,
        session_close_local=None,
        calendar_data_complete=True,
    )
    assert bounded_storage_ttl(45.0, crypto_sess, now) == 45.0

    with pytest.raises(ValueError, match="timezone-aware"):
        bounded_storage_ttl(300.0, sess_30s, datetime(2026, 11, 17, 10, 29, 30))


# ---------------------------------------------------------------------------
# 2. Session-differentiated TTL (2026-11-17T17:15-03:00)
# ---------------------------------------------------------------------------


async def test_byma_equity_and_fixed_income_ttls_diverge_after_1700(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
            {
                "ticker": "AAPL",
                "name": "Apple CEDEAR",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 15000.0,
            },
            {
                "ticker": "AL30",
                "name": "Bonar 30",
                "asset_type": "BOND",
                "currency": "ARS",
                "yahoo_symbol": "AL30.BA",
                "target_price": 800.0,
            },
        ],
    )
    http.routes["dolarapi.com"] = _dolarapi_payload()
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    http.routes["AAPL.BA"] = FakeResponse(200, _daily_payload(clock.now, 15200.0))
    http.routes["AL30.BA"] = FakeResponse(200, _daily_payload(clock.now, 830.0))

    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.calls_by_symbol["AAPL.BA"] == 1
    assert http.calls_by_symbol["AL30.BA"] == 1

    # At +45s: GGAL and AAPL (CORE, 45s) refresh; AL30 (CLOSED, 300s) does not.
    http.reset_counts()
    clock.advance(45)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.calls_by_symbol["AAPL.BA"] == 1
    assert http.calls_by_symbol["AL30.BA"] == 0

    # At +60s total (+15s since last equity fetch): AL30 still must NOT refresh.
    http.reset_counts()
    clock.advance(15)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["AL30.BA"] == 0

    # At +300s total: AL30 refreshes.
    http.reset_counts()
    clock.advance(240)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["AL30.BA"] == 1


# ---------------------------------------------------------------------------
# 3. Opening transition does not wait the remainder of 300 s
# ---------------------------------------------------------------------------


async def test_opening_transition_expires_marks_quote_cache_and_1d_bars(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
        ],
    )
    open_minus_1m = datetime(2026, 11, 17, 10, 29, 0, tzinfo=ART)
    open_exact = datetime(2026, 11, 17, 10, 30, 0, tzinfo=ART)
    clock.set(open_minus_1m)

    http.routes["dolarapi.com"] = _dolarapi_payload()
    http.routes["GGAL.BA?range=5d&interval=1d"] = FakeResponse(
        200, _daily_payload(clock.now, 5100.0)
    )
    http.routes["GGAL.BA?range=1d&interval=5m"] = FakeResponse(
        200, _intraday_payload(open_exact - timedelta(days=1), 5050.0, [5060.0, 5070.0, 5080.0])
    )

    # Provider quotes + 1D bars fetched at 10:29:00 (CLOSED)
    await Provider.fetch_live_quotes_batch()
    await Provider.fetch_live_historical_bars("GGAL", "1D")
    assert http.calls_by_symbol["GGAL.BA"] == 2  # 5d/1d + 1d/5m

    # At 10:29:45 still CLOSED: neither quotes nor 1D bars re-fetch
    http.reset_counts()
    clock.advance(45)
    await Provider.fetch_live_quotes_batch()
    await Provider.fetch_live_historical_bars("GGAL", "1D")
    assert http.calls_by_symbol["GGAL.BA"] == 0

    # At 10:30:00 (CORE): both quotes AND 1D bars expire immediately (not waiting 300 s)
    http.reset_counts()
    clock.set(open_exact)
    await Provider.fetch_live_quotes_batch()
    await Provider.fetch_live_historical_bars("GGAL", "1D")
    assert http.calls_by_symbol["GGAL.BA"] == 2

    # InMemoryQuoteCache + MarketHistoryService: cached at 10:29:00 expires at 10:30:00
    mono = FakeMonotonic(1000.0)
    cache = InMemoryQuoteCache(ttl_seconds=300.0, clock=mono)
    mgr = MultiCalendarSessionManager(
        clock=clock,
        catalog={"GGAL": {"ticker": "GGAL", "asset_type": "STOCK", "yahoo_symbol": "GGAL.BA"}},
    )

    class _FakeConnector:
        def __init__(self) -> None:
            self.calls = 0

        async def get_quote(self, ticker: str) -> MarketQuoteDTO:
            self.calls += 1
            return MarketQuoteDTO(ticker=ticker, price=Decimal("5100.00"), timestamp=clock.now)

    connector = _FakeConnector()
    service = MarketHistoryService(
        connector=connector,  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        cache=cache,
        session_manager=mgr,
    )
    clock.set(open_minus_1m)
    await service.get_quote_with_cache("GGAL")
    assert connector.calls == 1

    mono.advance(59.0)
    clock.set(open_minus_1m + timedelta(seconds=59))
    await service.get_quote_with_cache("GGAL")
    assert connector.calls == 1

    mono.advance(1.0)
    clock.set(open_exact)
    await service.get_quote_with_cache("GGAL")
    assert connector.calls == 2


# ---------------------------------------------------------------------------
# 4. Failed download retry backoff & concurrent de-duplication
# ---------------------------------------------------------------------------


async def test_failed_download_retries_at_45s_not_15s_and_force_queries_all(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
        ],
    )
    clock.set(datetime(2026, 11, 17, 19, 0, tzinfo=ART))  # CLOSED (300 s ok TTL)

    # Ticks at 0s, 15s, 30s, 45s while provider is down
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.fx_calls == 1

    for elapsed in (15, 30):
        http.reset_counts()
        clock.advance(15)
        await Provider.fetch_live_quotes_batch()
        assert http.calls_by_symbol["GGAL.BA"] == 0, f"unexpected retry at {elapsed}s"
        assert http.fx_calls == 0, f"unexpected FX retry at {elapsed}s"

    http.reset_counts()
    clock.advance(15)  # 45s total
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.fx_calls == 1

    # force_refresh=True queries immediately despite fresh mark
    http.reset_counts()
    await Provider.fetch_live_quotes_batch(force_refresh=True)
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.fx_calls == 1


async def test_concurrent_calls_do_not_duplicate_outbound_download(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
        ],
    )
    http.routes["dolarapi.com"] = _dolarapi_payload()
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    http.gate = asyncio.Event()
    http.started_first_get = asyncio.Event()

    t1 = asyncio.create_task(Provider.fetch_live_quotes_batch())
    await http.started_first_get.wait()
    t2 = asyncio.create_task(Provider.fetch_live_quotes_batch())
    await asyncio.sleep(0)
    http.gate.set()
    await asyncio.gather(t1, t2)

    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.fx_calls == 1


# ---------------------------------------------------------------------------
# 5. Follower recalculation & leader takeover
# ---------------------------------------------------------------------------


async def test_follower_recalculates_last_price_and_new_leader_respects_snapshot_marks(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
        ],
    )
    server = fakeredis.FakeServer()
    client = fakeredis.FakeAsyncRedis(server=server)
    store = RedisMarketStateStore(client)
    monkeypatch.setattr(Provider, "_STATE_STORE", store)
    try:
        t1 = clock.now - timedelta(seconds=10)
        assert await store.try_lead("old-leader") is True
        assert await store.publish_if_owner(
            "old-leader", _snapshot(7000.0, t1, open_price=6950.0, previous_close=6900.0)
        )

        await Provider.refresh_local_state()
        b1 = await Provider.fetch_live_quotes_batch(["GGAL"])
        assert b1["GGAL"]["last_price"] == 7000.0
        assert b1["GGAL"]["volume_shares"] == 0
        assert b1["GGAL"]["change_nominal"] == 100.0
        assert b1["GGAL"]["high_price"] == 7000.0
        assert b1["GGAL"]["low_price"] == 6950.0

        t2 = clock.now - timedelta(seconds=2)
        assert await store.publish_if_owner(
            "old-leader", _snapshot(7250.0, t2, open_price=7100.0, previous_close=7000.0)
        )
        await Provider.refresh_local_state()
        # The stored state itself is recalculated, not only the presented view.
        assert Provider._LIVE_STATE["GGAL"]["last_price"] == 7250.0
        b2 = await Provider.fetch_live_quotes_batch(["GGAL"])
        assert b2["GGAL"]["last_price"] == 7250.0
        assert b2["GGAL"]["change_nominal"] == 250.0
        assert b2["GGAL"]["change_pct"] == round(250.0 / 7000.0 * 100.0, 2)
        assert b2["GGAL"]["high_price"] == 7250.0
        assert b2["GGAL"]["low_price"] == 7100.0
        assert b2["GGAL"]["volume_shares"] == 0

        # Takeover: new leader observed GGAL & FX 2 s ago -> 0 HTTP calls
        async def no_series(*_args: Any, **_kwargs: Any) -> int:
            return 0

        monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)
        snapshot = await Provider.run_leader_fetch()
        assert http.client_creations == 0
        assert snapshot.real_prices["GGAL"]["price"] == 7250.0
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 6. BYMA holiday, zero micro-ticks, seed invariants, and real bars protection
# ---------------------------------------------------------------------------


async def test_holiday_no_micro_ticks_seed_invariants_and_no_seed_anchoring(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
                "volume_shares": 999999,
            },
            {
                "ticker": "AL30",
                "name": "Bonar 30",
                "asset_type": "BOND",
                "currency": "ARS",
                "yahoo_symbol": "AL30.BA",
                "target_price": 800.0,
                "volume_shares": 888888,
            },
        ],
    )
    clock.set(datetime(2026, 3, 24, 12, 0, tzinfo=ART))  # Día de la Memoria (BYMA holiday)

    # First call fails -> AL30 stays seed-only (no real price)
    b_seed = await Provider.fetch_live_quotes_batch()
    assert b_seed["is_market_open"] is False
    seed_q = b_seed["AL30"]
    assert (
        seed_q["last_price"]
        == seed_q["base_price"]
        == seed_q["open_price"]
        == seed_q["high_price"]
        == seed_q["low_price"]
        == seed_q["previous_close"]
    )
    assert seed_q["volume_shares"] == 0
    assert seed_q["data_freshness"] == DataFreshness.STALE.value
    assert seed_q["last_real_update_at"] is None
    assert seed_q["market_calendar"] == MarketCalendarId.BYMA_FIXED_INCOME.value
    assert seed_q["session_state"] == SessionState.CLOSED.value

    # Without real price or real bars, 1D returns []
    assert await Provider.fetch_live_historical_bars("AL30", "1D") == []

    # Real 1M bars must NOT be overwritten/anchored with a seed price when AL30 has no real price
    real_closes = [810.0 + i for i in range(6)]
    first_ts = int((clock.now - timedelta(days=10)).timestamp())
    http.routes["AL30.BA?range=1mo&interval=1d"] = FakeResponse(
        200,
        {
            "chart": {
                "result": [
                    {
                        "meta": {},
                        "timestamp": [first_ts + i * 86400 for i in range(len(real_closes))],
                        "indicators": {"quote": [{"close": real_closes}]},
                    }
                ]
            }
        },
    )
    bars_1m = await Provider.fetch_live_historical_bars("AL30", "1M")
    assert [b["close"] for b in bars_1m] == real_closes

    # GGAL gets a real price; across 100 reads last_price == base_price and volume is invariant
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5123.45, 5100.0, 5000.0))
    await Provider.fetch_live_quotes_batch(force_refresh=True)
    initial = (await Provider.fetch_live_quotes_batch(["GGAL"]))["GGAL"]
    vol_before = initial["volume_shares"]
    for _ in range(100):
        q = (await Provider.fetch_live_quotes_batch(["GGAL"]))["GGAL"]
        assert q["last_price"] == q["base_price"] == 5123.45
        assert q["volume_shares"] == vol_before
        assert q["market_calendar"] == MarketCalendarId.BYMA_EQUITY.value
        assert q["session_state"] == SessionState.CLOSED.value


# ---------------------------------------------------------------------------
# 7. US 23/5 & Crypto on 2027 DST boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "start_art",
    [
        datetime(2027, 3, 14, 22, 5, tzinfo=ART),  # 21:05 EDT -> OVERNIGHT
        datetime(2027, 11, 7, 23, 5, tzinfo=ART),  # 21:05 EST -> OVERNIGHT
    ],
)
async def test_us_and_crypto_ttls_on_2027_dst_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
    start_art: datetime,
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "market": "BYMA",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
            {
                "ticker": "SPY",
                "name": "SPDR S&P 500",
                "asset_type": "ETF",
                "market": "ARCA",
                "currency": "USD",
                "yahoo_symbol": "SPY",
                "target_price": 600.0,
            },
            {
                "ticker": "BTC",
                "name": "Bitcoin",
                "asset_type": "CRYPTO",
                "market": "CRYPTO",
                "currency": "USD",
                "yahoo_symbol": "BTC-USD",
                "target_price": 100000.0,
            },
        ],
    )
    clock.set(start_art)
    http.routes["dolarapi.com"] = _dolarapi_payload()
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    http.routes["chart/SPY?"] = FakeResponse(200, _daily_payload(clock.now, 610.0))
    http.routes["BTC-USD"] = FakeResponse(200, _daily_payload(clock.now, 101000.0))

    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1
    assert http.calls_by_symbol["SPY"] == 1
    assert http.calls_by_symbol["BTC-USD"] == 1

    # +45 s: only Crypto (45 s) refreshes
    http.reset_counts()
    clock.advance(45)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["BTC-USD"] == 1
    assert http.calls_by_symbol["SPY"] == 0
    assert http.calls_by_symbol["GGAL.BA"] == 0

    # +120 s total: US (120 s) refreshes; BYMA (300 s) does not
    http.reset_counts()
    clock.advance(75)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["SPY"] == 1
    assert http.calls_by_symbol["GGAL.BA"] == 0

    # +300 s total: BYMA refreshes
    http.reset_counts()
    clock.advance(180)
    await Provider.fetch_live_quotes_batch()
    assert http.calls_by_symbol["GGAL.BA"] == 1


# ---------------------------------------------------------------------------
# 8. WS hub heartbeat publishes newer generated_at with 0 HTTP calls
# ---------------------------------------------------------------------------


async def test_ws_hub_heartbeat_publishes_with_zero_http_and_fixed_last_real_update(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(
        monkeypatch,
        [
            {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "yahoo_symbol": "GGAL.BA",
                "target_price": 5000.0,
            },
        ],
    )
    server = fakeredis.FakeServer()
    client = fakeredis.FakeAsyncRedis(server=server)
    store = RedisMarketStateStore(client)
    hub = MarketWebSocketHub(
        store,
        redis_client=client,
        pubsub_client_factory=lambda: fakeredis.FakeAsyncRedis(server=server),
    )
    monkeypatch.setattr(Provider, "_STATE_STORE", store)
    http.routes["dolarapi.com"] = _dolarapi_payload()
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))

    async def no_series(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)
    try:
        t0 = clock.now
        snap1 = await Provider.run_leader_fetch()
        assert hub.publish_local(snap1) is True
        assert snap1.last_real_update_at == t0

        http.reset_counts()
        clock.advance(15)
        snap2 = await Provider.run_leader_fetch()
        assert http.client_creations == 0
        assert snap2.generated_at == t0 + timedelta(seconds=15)
        assert snap2.last_real_update_at == t0
        assert hub.publish_local(snap2) is True
        assert hub.latest is not None
        assert hub.latest[0].generated_at == snap2.generated_at
    finally:
        await hub.stop()
        await client.aclose()


# ---------------------------------------------------------------------------
# 9. Hypothesis properties
# ---------------------------------------------------------------------------


def test_ttl_monotonic_ordering() -> None:
    """ttl(CORE) <= ttl(PRE/POST) <= ttl(OVERNIGHT) <= ttl(CLOSED/MAINTENANCE) for all functions."""
    for fn in (quote_ttl_for_state, quote_cache_ttl_for_state, intraday_1d_ttl_for_state):
        assert fn(SessionState.CORE) <= fn(SessionState.PRE_MARKET)
        assert fn(SessionState.PRE_MARKET) == fn(SessionState.POST_MARKET)
        assert fn(SessionState.POST_MARKET) <= fn(SessionState.OVERNIGHT)
        assert fn(SessionState.OVERNIGHT) <= fn(SessionState.CLOSED)
        assert fn(SessionState.CLOSED) == fn(SessionState.MAINTENANCE)
        assert fn(SessionState.CONTINUOUS_24X7) == fn(SessionState.CORE)


@hypothesis_settings(max_examples=60, deadline=None)
@given(
    moment=st.datetimes(
        min_value=datetime(2026, 1, 1), max_value=datetime(2027, 12, 31), timezones=st.just(UTC)
    ),
    base_price=st.floats(
        min_value=1.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False
    ),
    volume=st.integers(min_value=0, max_value=50_000_000),
    reads=st.integers(min_value=1, max_value=10),
)
def test_property_no_micro_ticks_invariant_across_reads(
    moment: datetime,
    base_price: float,
    volume: int,
    reads: int,
) -> None:
    """Without new downloads, last_price == base_price and volume_shares stay constant."""
    rounded = round(base_price, 2)
    old_live = Provider._LIVE_STATE
    old_real = Provider._REAL_PRICES
    old_marks = Provider._SYNC_MARKS
    old_clock = Provider.__dict__["_CLOCK"]
    try:
        Provider._CLOCK = staticmethod(lambda: moment)
        Provider._LIVE_STATE = {
            "GGAL": {
                "ticker": "GGAL",
                "name": "Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "last_price": rounded,
                "base_price": rounded,
                "open_price": rounded,
                "high_price": rounded,
                "low_price": rounded,
                "previous_close": rounded,
                "change_pct": 0.0,
                "change_nominal": 0.0,
                "volume_shares": volume,
                "updated_at": datetime(2026, 11, 17, 15, 0, tzinfo=UTC).isoformat(),
                "data_source": "YAHOO_LIVE",
            }
        }
        Provider._REAL_PRICES = {}
        Provider._SYNC_MARKS = {}
        for _ in range(reads):
            batch = Provider._present_quotes(["GGAL"])
            q = batch["GGAL"]
            assert q["last_price"] == q["base_price"] == rounded
            assert q["volume_shares"] == volume
    finally:
        Provider._LIVE_STATE = old_live
        Provider._REAL_PRICES = old_real
        Provider._SYNC_MARKS = old_marks
        Provider._CLOCK = old_clock


@hypothesis_settings(max_examples=80, deadline=None)
@given(
    state=st.sampled_from(list(SessionState)),
    elapsed_fraction=st.floats(min_value=0.0, max_value=0.999),
)
def test_property_fresh_ok_mark_in_same_state_is_never_due(
    state: SessionState,
    elapsed_fraction: float,
) -> None:
    """With ok=True mark in the same state and 0 <= elapsed < ttl(state), key is never due."""
    attempted = datetime(2026, 11, 17, 15, 0, tzinfo=UTC)
    ttl = quote_ttl_for_state(state)
    now = attempted + timedelta(seconds=ttl * elapsed_fraction)
    old_marks = Provider._SYNC_MARKS
    try:
        Provider._SYNC_MARKS = {"GGAL": (attempted, state, True)}
        assert Provider._is_key_due("GGAL", state, now, force=False) is False
    finally:
        Provider._SYNC_MARKS = old_marks


# ---------------------------------------------------------------------------
# 10. Final verification: volume honesty, partial downloads, gaps in the spec map
# ---------------------------------------------------------------------------


def _item(ticker: str, asset_type: str = "STOCK", **extra: Any) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "name": ticker,
        "asset_type": asset_type,
        "currency": "ARS",
        "yahoo_symbol": f"{ticker}.BA",
        "target_price": 5000.0,
        "volume_shares": 999999,
        **extra,
    }


async def test_catalog_volume_is_never_presented_as_downloaded(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL"), _item("YPFD")])
    # Yahoo answers without regularMarketVolume; YPFD only answers through Google.
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    http.routes["quote/YPFD:BCBA"] = FakeResponse(200, text='ypfd <div data-last-price="4000.0">')

    batch = await Provider.fetch_live_quotes_batch()

    assert batch["GGAL"]["last_price"] == 5100.0
    assert batch["GGAL"]["volume_shares"] == 0
    assert batch["YPFD"]["last_price"] == 4000.0
    assert batch["YPFD"]["volume_shares"] == 0


async def test_cancelled_download_commits_finished_tickers(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL"), _item("YPFD")])
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    hang = asyncio.Event()
    plain_get = http.get

    async def get(url: str, **kwargs: Any) -> FakeResponse:
        if "YPFD" in url:
            await hang.wait()
        return await plain_get(url, **kwargs)

    monkeypatch.setattr(http, "get", get)
    task = asyncio.create_task(Provider.fetch_live_quotes_batch())
    while "GGAL" not in Provider._REAL_PRICES:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # A ticker stamped as freshly observed must show the price that was observed.
    assert Provider._LIVE_STATE["GGAL"]["base_price"] == 5100.0
    assert Provider._SYNC_MARKS["GGAL"][2] is True
    assert Provider._SYNC_MARKS["YPFD"][2] is False


async def test_one_broken_instrument_does_not_discard_the_others(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL"), _item("YPFD", target_price="not-a-number")])
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))

    await Provider._download_quotes_if_due(False)

    assert Provider._LIVE_STATE["GGAL"]["base_price"] == 5100.0
    assert Provider._SYNC_MARKS["GGAL"][2] is True
    assert Provider._SYNC_MARKS["YPFD"][2] is False


async def test_session_change_alone_makes_a_recent_mark_due(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL")])
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    clock.set(datetime(2026, 11, 17, 10, 29, 40, tzinfo=ART))
    await Provider.fetch_live_quotes_batch()

    http.reset_counts()
    clock.advance(20)  # 10:30:00, younger than every TTL
    await Provider.fetch_live_quotes_batch()

    assert http.calls_by_symbol["GGAL.BA"] == 1


async def test_serving_previous_state_counts_as_a_failed_download(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL")])
    clock.set(datetime(2026, 11, 17, 19, 0, tzinfo=ART))  # CLOSED
    http.routes["GGAL.BA"] = FakeResponse(200, _daily_payload(clock.now, 5100.0))
    await Provider.fetch_live_quotes_batch()

    http.routes.clear()
    clock.advance(300)
    await Provider.fetch_live_quotes_batch()
    http.reset_counts()
    clock.advance(45)
    await Provider.fetch_live_quotes_batch()

    assert http.calls_by_symbol["GGAL.BA"] == 1


def test_older_observation_never_replaces_a_newer_mark(
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, _http = provider_env
    Provider._update_sync_mark_if_newer("GGAL", clock.now, SessionState.CLOSED, False)
    older = clock.now - timedelta(seconds=30)
    Provider._update_sync_mark_if_newer("GGAL", older, SessionState.CLOSED, True)

    assert Provider._SYNC_MARKS["GGAL"] == (clock.now, SessionState.CLOSED, False)


async def test_leader_keeps_downloaded_range_and_volume_after_publishing(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL")])
    payload = _daily_payload(clock.now, 5100.0, 5050.0, 5000.0)
    payload["chart"]["result"][0]["meta"] |= {
        "regularMarketDayHigh": 5200.0,
        "regularMarketDayLow": 4900.0,
        "regularMarketVolume": 1234,
    }
    http.routes["GGAL.BA"] = FakeResponse(200, payload)

    async def no_series(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(Provider, "_refresh_prewarm_series", no_series)
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    store = RedisMarketStateStore(client)
    monkeypatch.setattr(Provider, "_STATE_STORE", store)
    try:
        assert await store.try_lead("leader") is True
        assert await store.publish_if_owner("leader", await Provider.run_leader_fetch())
        await Provider.refresh_local_state()
        own = (await Provider.fetch_live_quotes_batch(["GGAL"]))["GGAL"]
        assert (own["high_price"], own["low_price"], own["volume_shares"]) == (5200.0, 4900.0, 1234)

        # A newer snapshot derives the range but keeps the volume this process downloaded.
        clock.advance(20)
        assert Provider.adopt_snapshot(_snapshot(5300.0, clock.now, open_price=5050.0))
        adopted = (await Provider.fetch_live_quotes_batch(["GGAL"]))["GGAL"]
        assert adopted["volume_shares"] == 1234
    finally:
        await client.aclose()


async def test_bars_ttl_sent_to_redis_never_outlives_the_opening(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("GGAL")])
    clock.set(datetime(2026, 11, 17, 10, 29, 30, tzinfo=ART))
    opening = datetime(2026, 11, 16, 10, 30, tzinfo=ART)
    http.routes["GGAL.BA?range=1d&interval=5m"] = FakeResponse(
        200, _intraday_payload(opening, 5050.0, [5060.0, 5070.0, 5080.0, 5090.0, 5100.0])
    )
    http.routes["GGAL.BA?range=1mo&interval=1d"] = FakeResponse(
        200, _intraday_payload(opening, 5050.0, [5060.0, 5070.0, 5080.0, 5090.0, 5100.0])
    )
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(Provider, "_STATE_STORE", RedisMarketStateStore(client))
    try:
        await Provider.fetch_live_historical_bars("GGAL", "1D", as_leader=True)
        await Provider.fetch_live_historical_bars("GGAL", "1M", as_leader=True)
        ttls = [await client.pttl(key) async for key in client.scan_iter("*GGAL*1[DM]*")]
        assert len(ttls) == 2
        assert all(0 < ttl <= 30_000 for ttl in ttls)
    finally:
        await client.aclose()


async def test_fixed_income_candles_close_at_1700_inclusive(
    monkeypatch: pytest.MonkeyPatch,
    provider_env: tuple[FakeClock, CountingFakeHttp],
) -> None:
    clock, http = provider_env
    _set_universe(monkeypatch, [_item("AL30", "BOND")])
    clock.set(datetime(2026, 11, 17, 19, 0, tzinfo=ART))
    start = datetime(2026, 11, 17, 16, 55, tzinfo=ART)
    http.routes["AL30.BA?range=1d&interval=5m"] = FakeResponse(
        200, _intraday_payload(start, 800.0, [801.0, 802.0, 803.0])
    )

    bars = await Provider.fetch_live_historical_bars("AL30", "1D")

    assert [b["is_market_open"] for b in bars[:3]] == [True, True, False]


def test_api_dependency_injects_the_session_manager() -> None:
    from app.api import deps

    service = deps.get_market_service(db=None)  # type: ignore[arg-type]

    assert service.session_manager is deps.market_session_manager
    bond = service.session_manager.resolve_calendar("AL30").calendar
    assert bond is MarketCalendarId.BYMA_FIXED_INCOME
