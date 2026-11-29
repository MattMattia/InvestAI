"""
Security perimeter of the market quote, history and FX endpoints.

The market view is usable without login, so its cached reads stay public. Anything that lets
the caller choose what is fetched from an external provider, or persists data, needs a user.
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import app.models  # noqa: F401
import httpx
import pytest
import pytest_asyncio
from app.api.deps import get_db_session, get_market_service
from app.core.database import Base
from app.core.security import create_access_token, get_password_hash
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.market_history_service import MarketHistoryService
from app.infrastructure.db.models.market_data import MarketBarModel
from app.main import app
from app.models.user import UserModel
from app.schemas.market_data import MarketBarDTO, MarketQuoteDTO, Timeframe
from app.schemas.user import UserRole
from fastapi import Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

LIVE_QUOTES_URL = "/api/v1/market/live-quotes"
RANGE_URL = "/api/v1/market/history/GGAL?start_date=2024-01-02&end_date=2024-01-02&timeframe=1d"
CATALOG_HISTORY_URL = "/api/v1/market/history/GGAL?timeframe=1M"
UNLISTED_HISTORY_URL = "/api/v1/market/history/ZZZZ?timeframe=1M"
PROTECTED_URLS = [
    "/api/v1/market/quote/GGAL",
    "/api/v1/market/fx/mep",
    "/api/v1/market/fx/ccl",
    RANGE_URL,
]


class RecordingConnector:
    """Market connector double that records every outbound request."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_quote(self, ticker: str) -> MarketQuoteDTO:
        self.calls.append(ticker)
        return MarketQuoteDTO(
            ticker=ticker,
            price=Decimal("100"),
            bid=Decimal("99"),
            ask=Decimal("101"),
            volume=Decimal("10"),
            timestamp=datetime.now(UTC),
        )

    async def get_historical_bars(
        self,
        ticker: str,
        start_date: date,
        end_date: date,
        timeframe: Timeframe = Timeframe.D1,
    ) -> list[MarketBarDTO]:
        self.calls.append(ticker)
        price = Decimal("100")
        return [
            MarketBarDTO(
                timestamp=datetime(2024, 1, 2, 17, 0, tzinfo=UTC),
                open=price,
                high=price,
                low=price,
                close=price,
                volume=Decimal("10"),
            )
        ]


@pytest_asyncio.fixture
async def env() -> AsyncGenerator[tuple[httpx.AsyncClient, async_sessionmaker, list[str]], None]:
    """Isolated in-memory database, recording connector and HTTP client."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    connector = RecordingConnector()

    async def _override_get_db_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session
            await session.commit()

    def _override_get_market_service(
        db: AsyncSession = Depends(get_db_session),
    ) -> MarketHistoryService:
        return MarketHistoryService(connector=connector, session=db)

    app.dependency_overrides[get_db_session] = _override_get_db_session
    app.dependency_overrides[get_market_service] = _override_get_market_service
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, session_factory, connector.calls

    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture
def provider_calls(monkeypatch) -> list[tuple[Any, ...]]:
    """Replace the public provider so no test reaches the network."""
    calls: list[tuple[Any, ...]] = []

    async def _fake_batch(tickers=None, force_refresh: bool = False) -> dict[str, Any]:
        calls.append(("quotes", force_refresh))
        return {"quotes": []}

    async def _fake_bars(ticker: str, timeframe: str = "1M") -> list[dict[str, Any]]:
        calls.append(("bars", ticker, timeframe))
        return []

    monkeypatch.setattr(PublicMarket10YProvider, "fetch_live_quotes_batch", _fake_batch)
    monkeypatch.setattr(PublicMarket10YProvider, "fetch_live_historical_bars", _fake_bars)
    return calls


async def _auth_headers(
    session_factory: async_sessionmaker,
    *,
    is_active: bool = True,
    expires_delta: timedelta | None = None,
    role: UserRole = UserRole.VIEWER,
) -> dict[str, str]:
    async with session_factory() as session:
        user = UserModel(
            email=f"viewer_{uuid.uuid4().hex[:8]}@investai.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            full_name="Perimeter Test User",
            investor_profile="MODERATE",
            role=role,
            is_active=is_active,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    token = create_access_token(subject=str(user.id), role=role.value, expires_delta=expires_delta)
    return {"Authorization": f"Bearer {token}"}


async def _bar_count(session_factory: async_sessionmaker) -> int:
    async with session_factory() as session:
        return await session.scalar(select(func.count()).select_from(MarketBarModel))


@pytest.mark.parametrize("url", PROTECTED_URLS)
async def test_anonymous_gets_401_without_fetching_or_persisting(env, url) -> None:
    client, session_factory, connector_calls = env

    response = await client.get(url)

    assert response.status_code == 401
    assert response.json()["success"] is False
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert connector_calls == []
    assert await _bar_count(session_factory) == 0


@pytest.mark.parametrize("url", [url for url in PROTECTED_URLS if url != RANGE_URL])
async def test_authenticated_user_can_use_protected_urls(env, url) -> None:
    client, session_factory, connector_calls = env

    response = await client.get(url, headers=await _auth_headers(session_factory))

    assert response.status_code == 200
    assert connector_calls
    assert await _bar_count(session_factory) == 0


async def test_viewer_cannot_persist_bars(env) -> None:
    client, session_factory, connector_calls = env

    response = await client.get(RANGE_URL, headers=await _auth_headers(session_factory))

    assert response.status_code == 403
    assert response.json()["success"] is False
    assert connector_calls == []
    assert await _bar_count(session_factory) == 0


@pytest.mark.parametrize("role", [UserRole.TRADER, UserRole.ADMIN])
async def test_trader_and_admin_can_persist_bars(env, role) -> None:
    client, session_factory, connector_calls = env

    response = await client.get(RANGE_URL, headers=await _auth_headers(session_factory, role=role))

    assert response.status_code == 200
    assert connector_calls == ["GGAL"]
    assert await _bar_count(session_factory) == 1


@pytest.mark.parametrize("query", ["", "?refresh=true"])
async def test_anonymous_live_quotes_never_force_a_refresh(env, provider_calls, query) -> None:
    client, _, _ = env

    response = await client.get(f"{LIVE_QUOTES_URL}{query}")

    assert response.status_code == 200
    assert provider_calls == [("quotes", False)]


async def test_authenticated_user_can_force_a_refresh(env, provider_calls) -> None:
    client, session_factory, _ = env

    response = await client.get(
        f"{LIVE_QUOTES_URL}?refresh=true", headers=await _auth_headers(session_factory)
    )

    assert response.status_code == 200
    assert provider_calls == [("quotes", True)]


@pytest.mark.parametrize("kind", ["expired", "invalid"])
async def test_refresh_with_a_bad_token_returns_401_without_fetching(
    env, provider_calls, kind
) -> None:
    client, session_factory, _ = env
    headers = (
        await _auth_headers(session_factory, expires_delta=timedelta(minutes=-1))
        if kind == "expired"
        else {"Authorization": "Bearer not-a-token"}
    )

    response = await client.get(f"{LIVE_QUOTES_URL}?refresh=true", headers=headers)

    assert response.status_code == 401
    assert response.json()["success"] is False
    assert 'error="invalid_token"' in response.headers["WWW-Authenticate"]
    assert provider_calls == []


async def test_refresh_by_an_inactive_user_returns_403_without_fetching(
    env, provider_calls
) -> None:
    client, session_factory, _ = env
    headers = await _auth_headers(session_factory, is_active=False)

    response = await client.get(f"{LIVE_QUOTES_URL}?refresh=true", headers=headers)

    assert response.status_code == 403
    assert response.json()["success"] is False
    assert provider_calls == []


async def test_cached_live_quotes_stay_public_with_an_expired_token(env, provider_calls) -> None:
    client, session_factory, _ = env
    headers = await _auth_headers(session_factory, expires_delta=timedelta(minutes=-1))

    response = await client.get(LIVE_QUOTES_URL, headers=headers)

    assert response.status_code == 200
    assert provider_calls == [("quotes", False)]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}])
async def test_catalog_history_stays_public(env, provider_calls, headers) -> None:
    client, _, _ = env

    response = await client.get(CATALOG_HISTORY_URL, headers=headers)

    assert response.status_code == 200
    assert provider_calls == [("bars", "GGAL", "1M")]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}])
async def test_unlisted_history_requires_a_user(env, provider_calls, headers) -> None:
    client, _, _ = env

    response = await client.get(UNLISTED_HISTORY_URL, headers=headers)

    assert response.status_code == 401
    assert provider_calls == []


async def test_authenticated_user_can_read_unlisted_history(env, provider_calls) -> None:
    client, session_factory, _ = env

    response = await client.get(UNLISTED_HISTORY_URL, headers=await _auth_headers(session_factory))

    assert response.status_code == 200
    assert provider_calls == [("bars", "ZZZZ", "1M")]


@pytest.mark.parametrize(("requested", "forwarded"), [("1d", "1D"), ("1y", "1Y")])
async def test_live_history_accepts_chart_timeframes_in_any_case(
    env, provider_calls, requested, forwarded
) -> None:
    client, _, _ = env

    response = await client.get(f"/api/v1/market/history/GGAL?timeframe={requested}")

    assert response.status_code == 200
    assert provider_calls == [("bars", "GGAL", forwarded)]


@pytest.mark.parametrize("requested", ["X1", "D1", "3M"])
async def test_live_history_rejects_unknown_timeframe_without_fetching(
    env, provider_calls, requested
) -> None:
    client, _, _ = env

    response = await client.get(f"/api/v1/market/history/GGAL?timeframe={requested}")

    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "INVALID_TIMEFRAME"
    assert body["error"]["details"][0]["field"] == "timeframe"
    assert provider_calls == []


async def test_inactive_user_cannot_persist_bars(env) -> None:
    client, session_factory, connector_calls = env
    headers = await _auth_headers(session_factory, is_active=False)

    response = await client.get(RANGE_URL, headers=headers)

    assert response.status_code == 401
    assert connector_calls == []
    assert await _bar_count(session_factory) == 0


@pytest.mark.parametrize("bound", ["start_date", "end_date"])
async def test_anonymous_single_date_stays_in_live_mode(env, provider_calls, bound) -> None:
    client, session_factory, connector_calls = env

    response = await client.get(f"{CATALOG_HISTORY_URL}&{bound}=2024-01-02")

    assert response.status_code == 200
    assert connector_calls == []
    assert await _bar_count(session_factory) == 0
