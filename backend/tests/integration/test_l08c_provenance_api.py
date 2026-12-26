"""
Integration tests for L-08c Spec 02 (OBS-G1-05, OBS-G1-06):
- True per-quote and root data_source in leader and follower workers (§2.1)
- Honest historical bars without fabricated candles or synthetic 1D sessions (§2.2)
- Explicit simulation provenance markers in rebalancing, optimization, and backtest (§2.3)
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import fakeredis
import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services import market_data_provider as mdp
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.infrastructure.cache import codec
from app.infrastructure.cache.redis_market_state import RedisMarketStateStore
from app.infrastructure.market_data import ssrf_guard
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.idempotency import IdempotencyRecordModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.optimization import OptimizationResult, TailRiskMetrics
from app.schemas.risk import RebalancePlanResponse, RebalanceRequest
from app.schemas.user import UserRole
from app.services.idempotency_service import hash_rebalance_request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

ART = timezone(timedelta(hours=-3))
SESSION_DAY = datetime(2026, 11, 17, tzinfo=ART)  # Tuesday
NOW_UTC = SESSION_DAY.replace(hour=14, minute=0).astimezone(UTC)

SOVEREIGN_BONDS = ("AL30", "AL30D", "GD30", "GD30D", "AE38", "AE38D")

REBALANCE_SIMULATION_NOTICE = (
    "Los pesos objetivo se calcularon con retornos simulados "
    "(modelo factorial calibrado), no con historia real de mercado."
)
TAIL_RISK_SIMULATION_NOTICE = (
    "Métricas calculadas con retornos simulados (semilla fija), no con series históricas reales."
)
OPTIMIZATION_SYNTHETIC_NOTICE = (
    "Optimización y riesgo de cola calculados con retornos simulados "
    "(semilla fija), no con historia real de mercado."
)
OPTIMIZATION_PARTIAL_NOTICE = (
    "Pesos calculados con matriz de covarianza provista; "
    "riesgo de cola estimado con retornos simulados."
)
BACKTEST_SIMULATION_NOTICE = (
    "Simulación calculada con trayectorias de precios generadas (GBM), "
    "no con historia real de mercado."
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class _FakeHttpClient:
    """Routes outbound GETs by URL fragment; unmatched URLs simulate a network timeout."""

    def __init__(self) -> None:
        self.routes: dict[str, _FakeResponse] = {}
        self.requested: list[str] = []

    def factory(self, *_args: Any, **_kwargs: Any) -> _FakeHttpClient:
        return self

    async def __aenter__(self) -> _FakeHttpClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def get(self, url: str, **_kwargs: Any) -> _FakeResponse:
        self.requested.append(url)
        for fragment, response in self.routes.items():
            if fragment in url:
                return response
        raise httpx.ConnectTimeout("simulated timeout")


def _yahoo_bars_payload(
    closes: list[float], *, start: datetime, step_seconds: int
) -> dict[str, Any]:
    start_ts = int(start.timestamp())
    return {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketOpen": closes[0]},
                    "timestamp": [start_ts + i * step_seconds for i in range(len(closes))],
                    "indicators": {
                        "quote": [
                            {
                                "open": closes,
                                "high": [c + 5.0 for c in closes],
                                "low": [max(0.01, c - 5.0) for c in closes],
                                "close": closes,
                                "volume": [1000] * len(closes),
                            }
                        ]
                    },
                }
            ]
        }
    }


@pytest.fixture
def isolated_provider(monkeypatch: pytest.MonkeyPatch) -> _FakeHttpClient:
    """Isolated PublicMarket10YProvider state with outbound HTTP intercepted."""
    fake = _FakeHttpClient()
    monkeypatch.setattr(mdp.httpx, "AsyncClient", fake.factory)
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", lambda url, dns_resolver=None: url)
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_EXTERNAL_SYNC", NOW_UTC.timestamp())
    monkeypatch.setattr(Provider, "_FX_STATE", (1500.0, 1450.0))
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", NOW_UTC)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_FRESHNESS", None)
    monkeypatch.setattr(Provider, "_STATE_STORE", None)
    monkeypatch.setattr(Provider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(Provider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: NOW_UTC))
    monkeypatch.setattr(Provider, "_semaphore", asyncio.Semaphore(8))
    return fake


def _seed_real_price(
    ticker: str,
    *,
    price: float,
    source: str,
    previous_close: float | None = None,
) -> None:
    prev = previous_close if previous_close is not None else price
    inst = mdp.BYMA_CURATED_UNIVERSE_MAP[ticker]
    Provider._REAL_PRICES[ticker] = {
        "price": price,
        "previous_close": prev,
        "source": source,
        "observed_at": NOW_UTC.isoformat(),
        "market_time": NOW_UTC.isoformat(),
    }
    Provider._LIVE_STATE[ticker] = {
        "ticker": ticker,
        "name": inst["name"],
        "asset_type": inst["asset_type"],
        "currency": inst["currency"],
        "last_price": price,
        "base_price": price,
        "open_price": price,
        "high_price": price,
        "low_price": price,
        "previous_close": prev,
        "change_pct": 0.0,
        "change_nominal": 0.0,
        "volume_shares": 1000,
        "updated_at": NOW_UTC.isoformat(),
        "data_source": source,
        "ccl_rate": 1500.0,
        "mep_rate": 1450.0,
    }
    Provider._LAST_REAL_UPDATE_AT = NOW_UTC


async def _create_trader_with_portfolio(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    holdings_spec: list[tuple[str, str, Decimal, Decimal]],
    cash_ars: Decimal = Decimal("500000.00"),
) -> tuple[UserModel, dict[str, str], str]:
    user_uuid = uuid.uuid4()
    email = f"prov_{user_uuid.hex[:10]}@investai.test"
    portfolio_id = str(uuid.uuid4())
    user = UserModel(
        id=user_uuid,
        email=email,
        hashed_password=get_password_hash("StrongPass!123", rounds=4),
        full_name="Provenance Trader",
        is_active=True,
        role=UserRole.TRADER,
        investor_profile="MODERATE",
    )
    async with session_factory() as session:
        session.add(user)
        await session.flush()
        session.add(
            PortfolioModel(
                id=portfolio_id,
                user_id=str(user_uuid),
                name="Provenance Portfolio",
                cash_balance_ars=cash_ars,
                cash_balance_usd=Decimal("0.00"),
                investor_profile="MODERATE",
            )
        )
        await session.flush()
        for ticker, asset_type, qty, price in holdings_spec:
            existing = await session.get(AssetModel, ticker)
            if existing is None:
                session.add(
                    AssetModel(
                        ticker=ticker,
                        name=f"{ticker} Test",
                        asset_type=asset_type,
                        currency="ARS",
                    )
                )
                await session.flush()
            session.add(
                HoldingModel(
                    portfolio_id=portfolio_id,
                    asset_ticker=ticker,
                    quantity=qty,
                    average_buy_price=price,
                    current_price=price,
                )
            )
        await session.commit()

    token = create_access_token(user_uuid, UserRole.TRADER, email=email)
    return user, {"Authorization": f"Bearer {token}"}, portfolio_id


# ---------------------------------------------------------------------------
# Criterion 1 & 2: Quote provenance and root data_source (OBS-G1-06)
# ---------------------------------------------------------------------------


async def test_criterion_1_bonds_without_source_report_cache_fallback(
    async_client: httpx.AsyncClient,
    isolated_provider: _FakeHttpClient,
) -> None:
    """GET /market/live-quotes?category=BOND without bond prices reports CACHE_FALLBACK."""
    # Seed-only universe (no real prices downloaded)
    res_all = await async_client.get("/api/v1/market/live-quotes")
    assert res_all.status_code == 200
    assert "YAHOO_BCBA_LIVE_5S" not in res_all.text
    all_data = res_all.json()["data"]
    assert all_data["data_source"] == "CACHE_FALLBACK"
    assert all(q["data_source"] == "CACHE_FALLBACK" for q in all_data["quotes"])

    # Populate a Yahoo stock to ensure category=BOND still computes root over filtered_quotes
    _seed_real_price("GGAL", price=5100.0, source="YAHOO_LIVE")

    res_mixed_all = await async_client.get("/api/v1/market/live-quotes")
    assert res_mixed_all.status_code == 200
    assert "YAHOO_BCBA_LIVE_5S" not in res_mixed_all.text
    mixed_data = res_mixed_all.json()["data"]
    assert mixed_data["data_source"] == "YAHOO_LIVE"
    by_ticker_all = {q["ticker"]: q for q in mixed_data["quotes"]}
    assert by_ticker_all["GGAL"]["data_source"] == "YAHOO_LIVE"
    for bond in SOVEREIGN_BONDS:
        assert by_ticker_all[bond]["data_source"] == "CACHE_FALLBACK"

    res_bonds = await async_client.get("/api/v1/market/live-quotes?category=BOND")
    assert res_bonds.status_code == 200
    assert "YAHOO_BCBA_LIVE_5S" not in res_bonds.text
    bonds_data = res_bonds.json()["data"]
    assert bonds_data["data_source"] == "CACHE_FALLBACK"
    by_ticker_bonds = {q["ticker"]: q for q in bonds_data["quotes"]}
    for bond in SOVEREIGN_BONDS:
        assert bond in by_ticker_bonds
        assert by_ticker_bonds[bond]["data_source"] == "CACHE_FALLBACK"


async def test_criterion_2_mixed_yahoo_google_and_seed_sources(
    async_client: httpx.AsyncClient,
    isolated_provider: _FakeHttpClient,
) -> None:
    """Yahoo + Google + seed quotes report MULTI_SOURCE_LIVE at root and exact per-quote sources."""
    # Google-only + seeds -> GOOGLE_BCBA_LIVE
    _seed_real_price("YPFD", price=30500.0, source="GOOGLE_BCBA_LIVE")
    res_google = await async_client.get("/api/v1/market/live-quotes")
    assert res_google.status_code == 200
    assert res_google.json()["data"]["data_source"] == "GOOGLE_BCBA_LIVE"

    # Add Yahoo -> MULTI_SOURCE_LIVE
    _seed_real_price("GGAL", price=5200.0, source="YAHOO_LIVE")
    res_multi = await async_client.get("/api/v1/market/live-quotes")
    assert res_multi.status_code == 200
    assert "YAHOO_BCBA_LIVE_5S" not in res_multi.text
    data = res_multi.json()["data"]
    assert data["data_source"] == "MULTI_SOURCE_LIVE"
    by_ticker = {q["ticker"]: q for q in data["quotes"]}
    assert by_ticker["GGAL"]["data_source"] == "YAHOO_LIVE"
    assert by_ticker["YPFD"]["data_source"] == "GOOGLE_BCBA_LIVE"
    assert by_ticker["AL30"]["data_source"] == "CACHE_FALLBACK"


# ---------------------------------------------------------------------------
# Criterion 3: Follower worker adopting Redis v=1 snapshot (OBS-G1-06)
# ---------------------------------------------------------------------------


async def test_criterion_3_follower_preserves_sources_from_redis_v1_snapshot(
    isolated_provider: _FakeHttpClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A follower adopting a Redis v=1 snapshot preserves exact per-quote and root data_source."""
    assert codec.SCHEMA_VERSION == 1

    snapshot = MarketSnapshot(
        generated_at=NOW_UTC,
        last_external_sync_at=NOW_UTC,
        real_prices={
            "GGAL": {
                "price": 5300.0,
                "previous_close": 5200.0,
                "source": "YAHOO_LIVE",
                "observed_at": NOW_UTC.isoformat(),
            },
            "YPFD": {
                "price": 31000.0,
                "previous_close": 30500.0,
                "source": "GOOGLE_BCBA_LIVE",
                "observed_at": NOW_UTC.isoformat(),
            },
        },
        quotes={
            "GGAL": {
                "name": "Grupo Financiero Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": 5300.0,
                "open_price": 5250.0,
                "previous_close": 5200.0,
            },
            "YPFD": {
                "name": "YPF S.A.",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": 31000.0,
                "open_price": 30800.0,
                "previous_close": 30500.0,
            },
        },
        session_open={"GGAL": 5250.0, "YPFD": 30800.0},
        fx=(1500.0, 1450.0),
        fx_last_update_at=NOW_UTC,
        last_real_update_at=NOW_UTC,
    )

    server = fakeredis.FakeServer()
    client = fakeredis.FakeAsyncRedis(server=server)
    store = RedisMarketStateStore(client)
    try:
        assert await store.try_lead("leader-1") is True
        assert await store.publish_if_owner("leader-1", snapshot) is True

        # Pre-seed an existing entry in _LIVE_STATE to cover the update branch in _apply_snapshot
        Provider._LIVE_STATE["GGAL"] = {
            "ticker": "GGAL",
            "name": "Grupo Financiero Galicia",
            "asset_type": "STOCK",
            "currency": "ARS",
            "last_price": 4980.0,
            "base_price": 4980.0,
            "open_price": 4980.0,
            "high_price": 4980.0,
            "low_price": 4980.0,
            "previous_close": 4980.0,
            "change_pct": 0.0,
            "change_nominal": 0.0,
            "volume_shares": 0,
            "updated_at": NOW_UTC.isoformat(),
            "data_source": "CACHE_FALLBACK",
            "ccl_rate": 1500.0,
            "mep_rate": 1450.0,
        }
        monkeypatch.setattr(Provider, "_STATE_STORE", store)
        assert await Provider.refresh_local_state() is True

        # _apply_snapshot must copy source directly onto both updated and newly created entries
        assert Provider._LIVE_STATE["GGAL"]["data_source"] == "YAHOO_LIVE"
        assert Provider._LIVE_STATE["YPFD"]["data_source"] == "GOOGLE_BCBA_LIVE"

        presented = Provider._present_quotes(["GGAL", "YPFD", "AL30"])
        assert presented["data_source"] == "MULTI_SOURCE_LIVE"
        assert presented["GGAL"]["data_source"] == "YAHOO_LIVE"
        assert presented["YPFD"]["data_source"] == "GOOGLE_BCBA_LIVE"
        assert presented["AL30"]["data_source"] == "CACHE_FALLBACK"
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Criterion 4 & 5: Honest historical bars (OBS-G1-05)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("timeframe", ["1D", "1W", "1M", "1Y"])
async def test_criterion_4_history_empty_without_real_bars_even_with_real_price(
    async_client: httpx.AsyncClient,
    isolated_provider: _FakeHttpClient,
    timeframe: str,
) -> None:
    """Without real Yahoo bars, GET /market/history/AL30 returns 200 with [] in all 4 timeframes."""
    # Case A: no real price and no real bars
    res_no_price = await async_client.get(f"/api/v1/market/history/AL30?timeframe={timeframe}")
    assert res_no_price.status_code == 200
    assert res_no_price.json()["data"] == []

    # Case B: real price exists in _REAL_PRICES, still no real bars (specifically covers 1D)
    _seed_real_price("AL30", price=84000.0, source="GOOGLE_BCBA_LIVE")
    res_with_price = await async_client.get(f"/api/v1/market/history/AL30?timeframe={timeframe}")
    assert res_with_price.status_code == 200
    assert res_with_price.json()["data"] == []


async def test_criterion_5_partial_1w_bars_accepted_or_preserved_when_longer_cached(
    async_client: httpx.AsyncClient,
    isolated_provider: _FakeHttpClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial 3-bar 1W response is accepted when uncached, but never replaces a 30-bar cache."""
    partial_closes = [5010.0, 5025.0, 5040.0]
    isolated_provider.routes["GGAL.BA?range=5d&interval=1h"] = _FakeResponse(
        200,
        _yahoo_bars_payload(partial_closes, start=NOW_UTC - timedelta(hours=3), step_seconds=3600),
    )

    # 1. No prior cache -> returns the 3 partial bars, each stamped YAHOO_LIVE
    res_partial = await async_client.get("/api/v1/market/history/GGAL?timeframe=1W")
    assert res_partial.status_code == 200
    bars_partial = res_partial.json()["data"]
    assert len(bars_partial) == 3
    assert [b["close"] for b in bars_partial] == partial_closes
    assert all(b.get("data_source") == "YAHOO_LIVE" for b in bars_partial)

    # 2. Seed an expired 30-bar real cache, then Yahoo responds with only 3 bars -> keep 30
    cached_30 = [
        {
            "timestamp": (NOW_UTC - timedelta(hours=30 - i)).isoformat(),
            "open": 4900.0 + i,
            "high": 4905.0 + i,
            "low": 4895.0 + i,
            "close": 4900.0 + i,
            "volume": 1000,
            "vwap": 4900.0 + i,
            "is_market_open": True,
            "data_source": "YAHOO_LIVE",
        }
        for i in range(30)
    ]
    Provider._BARS_CACHE["GGAL:1W"] = (NOW_UTC - timedelta(hours=2), 60.0, cached_30)
    isolated_provider.requested.clear()

    res_preserved = await async_client.get("/api/v1/market/history/GGAL?timeframe=1W")
    assert res_preserved.status_code == 200
    bars_preserved = res_preserved.json()["data"]
    assert any("range=5d&interval=1h" in url for url in isolated_provider.requested)
    assert len(bars_preserved) == 30
    assert all(b.get("data_source") == "YAHOO_LIVE" for b in bars_preserved)

    # 3. Downloaded 1D bars carry YAHOO_LIVE while _flat_point extensions omit data_source
    _seed_real_price("GGAL", price=5100.0, source="YAHOO_LIVE")
    closed_utc = SESSION_DAY.replace(hour=19, minute=0).astimezone(UTC)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: closed_utc))
    isolated_provider.routes["GGAL.BA?range=1d&interval=5m"] = _FakeResponse(
        200,
        _yahoo_bars_payload(
            [5050.0, 5075.0, 5090.0],
            start=SESSION_DAY.replace(hour=10, minute=30),
            step_seconds=300,
        ),
    )
    res_1d = await async_client.get("/api/v1/market/history/GGAL?timeframe=1D")
    assert res_1d.status_code == 200
    bars_1d = res_1d.json()["data"]
    assert len(bars_1d) > 3
    assert all(b.get("data_source") == "YAHOO_LIVE" for b in bars_1d[:3])
    assert all("data_source" not in b for b in bars_1d[3:])


# ---------------------------------------------------------------------------
# Criterion 6: Simulation markers in Rebalancing, Optimization, and Backtest
# ---------------------------------------------------------------------------


async def test_criterion_6_rebalance_simulation_markers(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    isolated_provider: _FakeHttpClient,
) -> None:
    """Rebalancing declares simulated factor model weights vs non-simulated strategies."""
    _seed_real_price("GGAL", price=5000.0, source="YAHOO_LIVE")
    _seed_real_price("YPFD", price=30000.0, source="YAHOO_LIVE")

    _, headers, multi_pid = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[
            ("GGAL", "STOCK", Decimal("100"), Decimal("5000")),
            ("YPFD", "STOCK", Decimal("10"), Decimal("30000")),
        ],
    )

    # Quantitative strategies with >= 2 assets -> simulated
    for strategy in ("MODERATE", "CONSERVATIVE", "AGGRESSIVE"):
        res = await async_client.post(
            f"/api/v1/portfolios/{multi_pid}/rebalance?dry_run=true",
            headers=headers,
            json={"strategy": strategy},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["is_simulated_data"] is True
        assert body["returns_source"] == "SIMULATED_10Y_FACTOR_MODEL"
        assert body["simulation_notice"] == REBALANCE_SIMULATION_NOTICE

    # EQUAL_WEIGHT -> not simulated
    res_eq = await async_client.post(
        f"/api/v1/portfolios/{multi_pid}/rebalance?dry_run=true",
        headers=headers,
        json={"strategy": "EQUAL_WEIGHT"},
    )
    assert res_eq.status_code == 200
    body_eq = res_eq.json()
    assert body_eq["is_simulated_data"] is False
    assert body_eq["returns_source"] == "EQUAL_WEIGHT"
    assert body_eq["simulation_notice"] is None

    # Manual targets -> CUSTOM_TARGETS, not simulated
    res_custom = await async_client.post(
        f"/api/v1/portfolios/{multi_pid}/rebalance?dry_run=true",
        headers=headers,
        json={
            "targets": [
                {"ticker": "GGAL", "target_weight": "50"},
                {"ticker": "YPFD", "target_weight": "50"},
            ]
        },
    )
    assert res_custom.status_code == 200
    body_custom = res_custom.json()
    assert body_custom["is_simulated_data"] is False
    assert body_custom["returns_source"] == "CUSTOM_TARGETS"
    assert body_custom["simulation_notice"] is None

    # Single-asset portfolio -> SINGLE_ASSET, not simulated
    _, headers_single, single_pid = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[("GGAL", "STOCK", Decimal("50"), Decimal("5000"))],
    )
    res_single = await async_client.post(
        f"/api/v1/portfolios/{single_pid}/rebalance?dry_run=true",
        headers=headers_single,
        json={"strategy": "MODERATE"},
    )
    assert res_single.status_code == 200
    body_single = res_single.json()
    assert body_single["is_simulated_data"] is False
    assert body_single["returns_source"] == "SINGLE_ASSET"
    assert body_single["simulation_notice"] is None

    # Empty portfolio -> EQUAL_WEIGHT, not simulated
    _, headers_empty, empty_pid = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[],
    )
    res_empty = await async_client.post(
        f"/api/v1/portfolios/{empty_pid}/rebalance?dry_run=true",
        headers=headers_empty,
        json={"strategy": "MODERATE"},
    )
    assert res_empty.status_code == 200
    body_empty = res_empty.json()
    assert body_empty["is_simulated_data"] is False
    assert body_empty["returns_source"] == "EQUAL_WEIGHT"
    assert body_empty["simulation_notice"] is None


async def test_rebalance_legacy_idempotency_replay_validates_with_defaults(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    isolated_provider: _FakeHttpClient,
) -> None:
    """A pre-Spec-02 rebalance payload stored in idempotency_records replays cleanly with defaults."""
    _seed_real_price("GGAL", price=5000.0, source="YAHOO_LIVE")
    user, headers, portfolio_id = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[("GGAL", "STOCK", Decimal("10"), Decimal("5000"))],
    )

    request_body = {"targets": [{"ticker": "GGAL", "target_weight": "100"}]}
    req_model = RebalanceRequest.model_validate(request_body)
    req_hash = hash_rebalance_request(portfolio_id, req_model)
    idem_key = f"legacy-reb-{uuid.uuid4().hex[:12]}"

    # Stored payload as persisted before Spec 02 (no returns_source / is_simulated_data / simulation_notice)
    legacy_payload: dict[str, Any] = {
        "portfolio_id": portfolio_id,
        "strategy_used": "CUSTOM_TARGETS",
        "asset_metrics": [],
        "orders": [],
        "total_buy_amount": "0.00",
        "total_sell_amount": "0.00",
        "net_cash_flow": "0.00",
        "available_cash": "500000.00",
        "is_liquidity_sufficient": True,
        "liquidity_warning": None,
    }
    validated = RebalancePlanResponse.model_validate(legacy_payload)
    assert validated.returns_source == "CUSTOM_TARGETS"
    assert validated.is_simulated_data is False
    assert validated.simulation_notice is None

    async with session_factory() as session:
        session.add(
            IdempotencyRecordModel(
                user_id=str(user.id),
                organization_id=None,
                scope="portfolios.rebalance",
                idempotency_key=idem_key,
                request_hash=req_hash,
                response_status=200,
                response_payload=legacy_payload,
            )
        )
        await session.commit()

    res = await async_client.post(
        f"/api/v1/portfolios/{portfolio_id}/rebalance",
        headers={**headers, "Idempotency-Key": idem_key},
        json=request_body,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["portfolio_id"] == portfolio_id
    assert body["returns_source"] == "CUSTOM_TARGETS"
    assert body["is_simulated_data"] is False
    assert body["simulation_notice"] is None


async def test_criterion_6_optimization_and_tail_risk_simulation_markers(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    isolated_provider: _FakeHttpClient,
) -> None:
    """Optimization and tail-risk endpoints accurately flag synthetic, partial, user, and empty inputs."""
    # Schema defaults must be coherent when is_simulated_data defaults to True
    default_tail = TailRiskMetrics(
        skewness=0.0,
        kurtosis=0.0,
        var_historical=0.02,
        var_parametric=0.02,
        cvar_historical=0.03,
    )
    assert default_tail.returns_source == "SYNTHETIC_RETURNS"
    assert default_tail.is_simulated_data is True
    assert default_tail.simulation_notice == TAIL_RISK_SIMULATION_NOTICE

    default_opt = OptimizationResult(
        portfolio_id="p-default",
        method="MINIMUM_VARIANCE",
        weights={"GGAL": 1.0},
        expected_annual_volatility=0.25,
    )
    assert default_opt.returns_source == "SYNTHETIC_RETURNS"
    assert default_opt.is_simulated_data is True
    assert default_opt.simulation_notice == OPTIMIZATION_SYNTHETIC_NOTICE

    _seed_real_price("GGAL", price=5000.0, source="YAHOO_LIVE")
    _seed_real_price("YPFD", price=30000.0, source="YAHOO_LIVE")

    _, headers, pid = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[
            ("GGAL", "STOCK", Decimal("100"), Decimal("5000")),
            ("YPFD", "STOCK", Decimal("10"), Decimal("30000")),
        ],
    )
    user_returns = [
        [0.01, -0.005],
        [-0.02, 0.015],
        [0.005, 0.008],
        [0.012, -0.01],
        [-0.004, 0.006],
    ]
    user_cov = [[0.0004, 0.0001], [0.0001, 0.0009]]

    for endpoint in ("optimize/minimum-variance", "optimize/risk-parity"):
        # 1. No returns / no covariance -> SYNTHETIC_RETURNS
        res_syn = await async_client.post(f"/api/v1/portfolios/{pid}/{endpoint}", headers=headers)
        assert res_syn.status_code == 200
        body_syn = res_syn.json()
        assert body_syn["is_simulated_data"] is True
        assert body_syn["returns_source"] == "SYNTHETIC_RETURNS"
        assert body_syn["simulation_notice"] == OPTIMIZATION_SYNTHETIC_NOTICE
        assert body_syn["tail_metrics"]["is_simulated_data"] is True
        assert body_syn["tail_metrics"]["returns_source"] == "SYNTHETIC_RETURNS"
        assert body_syn["tail_metrics"]["simulation_notice"] == TAIL_RISK_SIMULATION_NOTICE

        # 2. Only covariance_matrix -> PARTIAL_SYNTHETIC_TAIL (nested tail_metrics = SYNTHETIC_RETURNS)
        res_cov = await async_client.post(
            f"/api/v1/portfolios/{pid}/{endpoint}",
            headers=headers,
            json={"covariance_matrix": user_cov},
        )
        assert res_cov.status_code == 200
        body_cov = res_cov.json()
        assert body_cov["is_simulated_data"] is True
        assert body_cov["returns_source"] == "PARTIAL_SYNTHETIC_TAIL"
        assert body_cov["simulation_notice"] == OPTIMIZATION_PARTIAL_NOTICE
        assert body_cov["tail_metrics"]["is_simulated_data"] is True
        assert body_cov["tail_metrics"]["returns_source"] == "SYNTHETIC_RETURNS"
        assert body_cov["tail_metrics"]["simulation_notice"] == TAIL_RISK_SIMULATION_NOTICE

        # 3. Returns provided -> USER_SUPPLIED, not simulated
        res_ret = await async_client.post(
            f"/api/v1/portfolios/{pid}/{endpoint}",
            headers=headers,
            json={"returns": user_returns},
        )
        assert res_ret.status_code == 200
        body_ret = res_ret.json()
        assert body_ret["is_simulated_data"] is False
        assert body_ret["returns_source"] == "USER_SUPPLIED"
        assert body_ret["simulation_notice"] is None
        assert body_ret["tail_metrics"]["is_simulated_data"] is False
        assert body_ret["tail_metrics"]["returns_source"] == "USER_SUPPLIED"
        assert body_ret["tail_metrics"]["simulation_notice"] is None

        # 4. Both covariance_matrix and returns -> USER_SUPPLIED, not simulated
        res_both = await async_client.post(
            f"/api/v1/portfolios/{pid}/{endpoint}",
            headers=headers,
            json={"covariance_matrix": user_cov, "returns": user_returns},
        )
        assert res_both.status_code == 200
        body_both = res_both.json()
        assert body_both["is_simulated_data"] is False
        assert body_both["returns_source"] == "USER_SUPPLIED"
        assert body_both["simulation_notice"] is None
        assert body_both["tail_metrics"]["is_simulated_data"] is False
        assert body_both["tail_metrics"]["returns_source"] == "USER_SUPPLIED"
        assert body_both["tail_metrics"]["simulation_notice"] is None

    # Standalone /tail-risk endpoint
    res_tail_syn = await async_client.post(f"/api/v1/portfolios/{pid}/tail-risk", headers=headers)
    assert res_tail_syn.status_code == 200
    tail_syn = res_tail_syn.json()
    assert tail_syn["is_simulated_data"] is True
    assert tail_syn["returns_source"] == "SYNTHETIC_RETURNS"
    assert tail_syn["simulation_notice"] == TAIL_RISK_SIMULATION_NOTICE

    res_tail_user = await async_client.post(
        f"/api/v1/portfolios/{pid}/tail-risk",
        headers=headers,
        json={"returns": user_returns},
    )
    assert res_tail_user.status_code == 200
    tail_user = res_tail_user.json()
    assert tail_user["is_simulated_data"] is False
    assert tail_user["returns_source"] == "USER_SUPPLIED"
    assert tail_user["simulation_notice"] is None

    # Empty portfolio -> NONE, is_simulated_data=False
    _, empty_headers, empty_pid = await _create_trader_with_portfolio(
        session_factory,
        holdings_spec=[],
    )
    for endpoint in ("optimize/minimum-variance", "optimize/risk-parity"):
        res_e = await async_client.post(
            f"/api/v1/portfolios/{empty_pid}/{endpoint}", headers=empty_headers
        )
        assert res_e.status_code == 200
        body_e = res_e.json()
        assert body_e["is_simulated_data"] is False
        assert body_e["returns_source"] == "NONE"
        assert body_e["simulation_notice"] is None
        assert body_e["tail_metrics"]["is_simulated_data"] is False
        assert body_e["tail_metrics"]["returns_source"] == "NONE"
        assert body_e["tail_metrics"]["simulation_notice"] is None

    res_tail_empty = await async_client.post(
        f"/api/v1/portfolios/{empty_pid}/tail-risk", headers=empty_headers
    )
    assert res_tail_empty.status_code == 200
    tail_empty = res_tail_empty.json()
    assert tail_empty["is_simulated_data"] is False
    assert tail_empty["returns_source"] == "NONE"
    assert tail_empty["simulation_notice"] is None


async def test_criterion_6_backtest_simulation_markers(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """POST /backtest/run marks GBM_SIMULATION as simulated and CUSTOM_PRICES as non-simulated."""
    _, headers, _ = await _create_trader_with_portfolio(session_factory, holdings_spec=[])

    # 1. Without custom_prices -> GBM_SIMULATION, is_simulated_data=True
    res_gbm = await async_client.post(
        "/api/v1/backtest/run",
        headers=headers,
        json={
            "initial_capital": 100_000.0,
            "tickers": ["GGAL", "YPFD"],
            "start_date": "2024-01-02",
            "end_date": "2024-03-29",
            "rebalance_frequency": "MONTHLY",
        },
    )
    assert res_gbm.status_code == 200, res_gbm.text
    body_gbm = res_gbm.json()
    assert body_gbm["price_series_source"] == "GBM_SIMULATION"
    assert body_gbm["is_simulated_data"] is True
    assert body_gbm["simulation_notice"] == BACKTEST_SIMULATION_NOTICE

    # 2. With custom_prices -> CUSTOM_PRICES, is_simulated_data=False
    res_custom = await async_client.post(
        "/api/v1/backtest/run",
        headers=headers,
        json={
            "initial_capital": 100_000.0,
            "tickers": ["GGAL", "YPFD"],
            "start_date": "2024-01-02",
            "end_date": "2024-01-08",
            "rebalance_frequency": "DAILY",
            "custom_prices": {
                "GGAL": {
                    "2024-01-02": 100.0,
                    "2024-01-03": 102.0,
                    "2024-01-04": 101.0,
                    "2024-01-05": 104.0,
                    "2024-01-08": 106.0,
                },
                "YPFD": {
                    "2024-01-02": 200.0,
                    "2024-01-03": 199.0,
                    "2024-01-04": 202.0,
                    "2024-01-05": 205.0,
                    "2024-01-08": 208.0,
                },
            },
        },
    )
    assert res_custom.status_code == 200, res_custom.text
    body_custom = res_custom.json()
    assert body_custom["price_series_source"] == "CUSTOM_PRICES"
    assert body_custom["is_simulated_data"] is False
    assert body_custom["simulation_notice"] is None
