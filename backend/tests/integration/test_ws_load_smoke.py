"""
Smoke of the ``/ws/market`` fan-out on the real app (L-06, T-1.2.7, D5).

25 authenticated sockets on ``memory`` mode: every published snapshot reaches every socket and
every socket unregisters on close. Latency is not measured here; the versioned run is
``scripts/ws_load_test.py``. The app runs on the test's own loop (not Starlette's
``TestClient`` portal) because the harness session (ADR-0007) is bound to that loop.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from app.core.security import create_access_token
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.infrastructure.cache.redis_market_state import InMemoryMarketStateStore
from app.infrastructure.realtime.ws_market_hub import MarketWebSocketHub
from app.main import app
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.unit.ws_asgi_client import AsgiWebSocket

pytestmark = pytest.mark.integration

USERS = 5
SOCKETS_PER_USER = 5
ROUNDS = 3
NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)


def _snapshot(generated_at: datetime) -> MarketSnapshot:
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=generated_at,
        real_prices={
            "GGAL": {
                "price": 7000.0,
                "previous_close": 6900.0,
                "source": "YAHOO_LIVE",
                "observed_at": generated_at.isoformat(),
            }
        },
        quotes={
            "GGAL": {
                "name": "Grupo Galicia",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": 7000.0,
                "open_price": 6950.0,
                "previous_close": 6900.0,
            }
        },
        session_open={"GGAL": 6950.0},
        fx=(1700.5, 1650.25),
        fx_last_update_at=generated_at,
        last_real_update_at=generated_at,
    )


@pytest.fixture
async def tokens(session_factory: async_sessionmaker[AsyncSession]) -> list[str]:
    ids = [uuid.uuid4() for _ in range(USERS)]
    async with session_factory() as session:
        for index, user_id in enumerate(ids):
            session.add(
                UserModel(
                    id=user_id,
                    email=f"ws-smoke-{index}@investai.internal",
                    hashed_password="not-a-real-hash",
                    full_name=f"WS smoke {index}",
                    role=UserRole.TRADER,
                    is_active=True,
                )
            )
        await session.commit()
    return [create_access_token(user_id, UserRole.TRADER) for user_id in ids]


@pytest.fixture
async def wired(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[InMemoryMarketStateStore, MarketWebSocketHub], None]:
    for name, value in (
        ("_LIVE_STATE", {}),
        ("_SESSION_OPEN", {}),
        ("_REAL_PRICES", {}),
        ("_L1_GENERATED_AT", None),
        ("_FX_LAST_UPDATE_AT", None),
        ("_LAST_REAL_UPDATE_AT", None),
    ):
        monkeypatch.setattr(Provider, name, value)
    store = InMemoryMarketStateStore()
    hub = MarketWebSocketHub(store)
    await hub.start()
    monkeypatch.setattr(app.state, "market_ws_hub", hub, raising=False)
    yield store, hub
    await hub.stop()


async def test_fan_out_reaches_every_socket_and_every_socket_unregisters(
    wired: tuple[InMemoryMarketStateStore, MarketWebSocketHub], tokens: list[str]
) -> None:
    store, hub = wired
    sockets: list[AsgiWebSocket] = []
    for token in tokens:
        for _ in range(SOCKETS_PER_USER):
            ws = AsgiWebSocket(app)
            await ws.connect()
            await ws.authenticate(token)
            assert (await ws.receive_json())["type"] == "auth.ok"
            sockets.append(ws)
    assert hub.active_connections == USERS * SOCKETS_PER_USER

    for second in range(ROUNDS):
        generated_at = NOW + timedelta(seconds=second)
        assert await store.publish_if_owner("leader", _snapshot(generated_at)) is True
        for ws in sockets:
            frame = await ws.receive_json()
            assert frame["type"] == "market.snapshot"
            assert frame["data"]["generated_at"] == generated_at.isoformat()

    for ws in sockets:
        await ws.disconnect()
    assert hub.active_connections == 0

    # Every per-user slot was released: a full set of sockets fits again for each user.
    again = []
    for _ in range(SOCKETS_PER_USER):
        ws = AsgiWebSocket(app)
        await ws.connect()
        await ws.authenticate(tokens[0])
        assert (await ws.receive_json())["type"] == "auth.ok"
        again.append(ws)
    for ws in again:
        await ws.disconnect()
    assert hub.active_connections == 0
