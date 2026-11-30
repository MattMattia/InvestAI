"""
Security perimeter of the 10Y market metrics endpoints (T-1.1.5, T-1.0.1).
"""

import uuid
from collections.abc import AsyncGenerator

import app.models  # noqa: F401
import httpx
import pytest
import pytest_asyncio
from app.api.deps import get_db_session
from app.api.v1.endpoints import market as market_endpoints
from app.core.database import Base
from app.core.security import create_access_token, get_password_hash
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.main import app
from app.models.asset import AssetModel
from app.models.user import UserModel
from app.schemas.market_data import AssetFundamentalQuantMetricsDTO
from app.schemas.user import UserRole
from app.services.market_price_sync import MarketPriceSync
from pydantic import model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

METRICS_URL = "/api/v1/market/metrics/NVDA"
SYNC_URL = "/api/v1/market/sync-metrics"


@pytest_asyncio.fixture
async def env() -> AsyncGenerator[tuple[httpx.AsyncClient, async_sessionmaker], None]:
    """Isolated in-memory database and HTTP client."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = _override_get_db_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, session_factory

    app.dependency_overrides.clear()
    await engine.dispose()


async def _auth_headers(session_factory: async_sessionmaker, role: UserRole) -> dict[str, str]:
    async with session_factory() as session:
        user = UserModel(
            email=f"{role.value.lower()}_{uuid.uuid4().hex[:8]}@investai.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            full_name="Perimeter Test User",
            investor_profile="MODERATE",
            role=role,
            is_active=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    token = create_access_token(subject=str(user.id), role=role.value)
    return {"Authorization": f"Bearer {token}"}


async def _seed_asset(session_factory: async_sessionmaker, payload: dict | None) -> None:
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker="NVDA",
                name="NVIDIA CEDEAR",
                asset_type="CEDEAR",
                currency="ARS",
                sector="TECHNOLOGY",
                market="BYMA",
                metrics_payload=payload,
            )
        )
        await session.commit()


async def _stored_payload(session_factory: async_sessionmaker) -> dict | None:
    async with session_factory() as session:
        return await session.scalar(
            select(AssetModel.metrics_payload).where(AssetModel.ticker == "NVDA")
        )


@pytest.fixture
def network_calls(monkeypatch) -> list[bool]:
    """Replace the provider so live=true never reaches the network."""
    calls: list[bool] = []
    original = PublicMarket10YProvider.fetch_live_or_calibrated_metrics

    async def _fake(ticker: str, attempt_network: bool = False) -> dict:
        calls.append(attempt_network)
        meta = await original(ticker, attempt_network=False)
        if attempt_network:
            meta["data_source"] = "YAHOO_FINANCE_V8_LIVE_10Y"
        return meta

    monkeypatch.setattr(PublicMarket10YProvider, "fetch_live_or_calibrated_metrics", _fake)
    return calls


async def _asset_count(session_factory: async_sessionmaker) -> int:
    async with session_factory() as session:
        return await session.scalar(select(func.count()).select_from(AssetModel))


@pytest.mark.parametrize(("method", "url"), [("GET", METRICS_URL), ("POST", SYNC_URL)])
async def test_market_metrics_endpoints_reject_anonymous_with_401(env, method, url) -> None:
    client, session_factory = env

    response = await client.request(method, url)

    assert response.status_code == 401
    assert response.json()["success"] is False
    assert await _asset_count(session_factory) == 0


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.TRADER])
async def test_sync_metrics_rejects_non_admin_with_403(env, role) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, role)

    response = await client.post(SYNC_URL, headers=headers)

    assert response.status_code == 403
    assert response.json()["success"] is False
    assert await _asset_count(session_factory) == 0


async def test_sync_metrics_allows_admin_and_persists_catalog(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.ADMIN)

    response = await client.post(SYNC_URL, headers=headers)

    assert response.status_code == 200
    synced = response.json()["data"]["synced_count"]
    assert synced >= 20
    assert await _asset_count(session_factory) == synced


async def test_get_metrics_does_not_create_rows(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["data_source"] == "BYMA_CALIBRATED_10Y_ENGINE"
    assert await _asset_count(session_factory) == 0


async def test_viewer_gets_persisted_metrics_without_rewriting_them(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)
    persisted = {"reference_price": 12345.5, "data_source": "YAHOO_FINANCE"}
    await _seed_asset(session_factory, persisted)

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ticker"] == "NVDA"
    assert data["reference_price"] == 12345.5
    # A partial payload does not relabel the calibrated metrics around it
    assert data["data_source"] == "BYMA_CALIBRATED_10Y_ENGINE"
    assert data["cagr_annualized"] > 0
    assert await _stored_payload(session_factory) == persisted


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.TRADER])
async def test_live_metrics_reject_non_admin_with_403(env, network_calls, role) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, role)

    response = await client.get(f"{METRICS_URL}?live=true", headers=headers)

    assert response.status_code == 403
    assert network_calls == []


async def test_admin_live_metrics_are_returned_without_persisting(env, network_calls) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.ADMIN)
    persisted = {"reference_price": 12345.5, "data_source": "YAHOO_FINANCE"}
    await _seed_asset(session_factory, persisted)

    response = await client.get(f"{METRICS_URL}?live=true", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["data_source"] == "YAHOO_FINANCE_V8_LIVE_10Y"
    assert network_calls == [True]
    assert await _stored_payload(session_factory) == persisted
    assert await _asset_count(session_factory) == 1


async def test_get_metrics_after_background_price_sync(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)
    await _seed_asset(session_factory, None)
    await MarketPriceSync(session_factory).persist(
        {"NVDA": {"price": 15000.0, "previous_close": 14500.0, "source": "YAHOO_FINANCE"}}
    )

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["reference_price"] == 15000.0
    # Only the price is live; the 10Y metrics are still the calibrated ones
    assert data["data_source"] == "BYMA_CALIBRATED_10Y_ENGINE"


async def test_get_metrics_keeps_the_source_of_a_complete_stored_set(env, network_calls) -> None:
    client, session_factory = env
    admin = await _auth_headers(session_factory, UserRole.ADMIN)
    await client.post(f"{SYNC_URL}?live=true", headers=admin)
    headers = await _auth_headers(session_factory, UserRole.VIEWER)

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["data_source"] == "YAHOO_FINANCE_V8_LIVE_10Y"


async def test_get_metrics_falls_back_to_calibrated_for_malformed_stored_values(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)
    base = await PublicMarket10YProvider.fetch_live_or_calibrated_metrics("NVDA")
    await _seed_asset(
        session_factory,
        {"cagr_annualized": "not-a-number", "data_points_count": [1], "reference_price": 12345.5},
    )

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["cagr_annualized"] == base["cagr_annualized"]
    assert data["data_points_count"] == base["data_points_count"]
    assert data["reference_price"] == 12345.5


class _RejectsHighSharpeDTO(AssetFundamentalQuantMetricsDTO):
    """A model-level rule: its validation error has an empty loc, so no single field is blamed."""

    @model_validator(mode="after")
    def _reject_implausible_sharpe(self) -> "_RejectsHighSharpeDTO":
        if self.sharpe_ratio > 50:
            raise ValueError("implausible sharpe ratio")
        return self


async def test_get_metrics_falls_back_to_calibrated_on_model_level_errors(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)
    monkeypatch.setattr(market_endpoints, "AssetFundamentalQuantMetricsDTO", _RejectsHighSharpeDTO)
    base = await PublicMarket10YProvider.fetch_live_or_calibrated_metrics("NVDA")
    await _seed_asset(session_factory, {"sharpe_ratio": 99.0, "reference_price": 12345.5})

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["sharpe_ratio"] == base["sharpe_ratio"]
    assert data["reference_price"] == base["reference_price"]


async def test_get_metrics_ignores_stored_identity_and_null_fields(env) -> None:
    client, session_factory = env
    headers = await _auth_headers(session_factory, UserRole.VIEWER)
    # Reconciliation builds the payload from the uploader's statement text.
    await _seed_asset(
        session_factory,
        {"name": "free text from another user", "currency": "XXX", "cagr_annualized": None},
    )

    response = await client.get(METRICS_URL, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["name"] != "free text from another user"
    assert data["currency"] != "XXX"
    assert data["cagr_annualized"] > 0
