"""
``/ws/market``: Redis Pub/Sub fan-out and the authenticated market socket (L-06, T-1.2.7).

The app is driven in-process on the test loop (``ws_asgi_client``) so a hub on ``fakeredis``
behaves like one uvicorn worker. Two apps over the same fake server stand for two workers.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial

import fakeredis
import pytest
from app.api.v1.endpoints import ws_market
from app.core.config import Settings
from app.core.security import create_access_token, create_refresh_token
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.infrastructure.cache import codec
from app.infrastructure.cache.redis_market_state import (
    SNAPSHOT_KEY,
    InMemoryMarketStateStore,
    RedisMarketStateStore,
    build_redis_client,
    market_events_channel,
)
from app.infrastructure.realtime.connection_limiter import conns_key
from app.infrastructure.realtime.ws_market_hub import (
    MarketWebSocketHub,
    WsLimits,
    build_pubsub_client,
)
from app.models.user import UserModel
from app.schemas.user import UserRole
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.unit.ws_asgi_client import AsgiWebSocket, HandshakeRejected, ServerClosed

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
ALLOWED_ORIGIN = "http://localhost:5173"

FAST = WsLimits(
    auth_timeout_seconds=0.3,
    ping_interval_seconds=30.0,
    idle_timeout_seconds=90.0,
    send_timeout_seconds=0.2,
    close_timeout_seconds=0.1,
    max_message_bytes=4096,
    max_messages_per_window=10,
    message_window_seconds=10.0,
    max_connections_per_user=5,
    max_connections_per_worker=250,
    lease_seconds=90.0,
    stop_timeout_seconds=1.0,
)


def _snapshot(price: float = 7000.0, generated_at: datetime = NOW) -> MarketSnapshot:
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=generated_at,
        real_prices={
            "GGAL": {
                "price": price,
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
                "base_price": price,
                "open_price": 6950.0,
                "previous_close": 6900.0,
            }
        },
        session_open={"GGAL": 6950.0},
        fx=(1700.5, 1650.25),
        fx_last_update_at=generated_at,
        last_real_update_at=generated_at,
    )


def _token(user_id: uuid.UUID, minutes: float = 30.0) -> str:
    return create_access_token(user_id, UserRole.TRADER, expires_delta=timedelta(minutes=minutes))


def _app(hub: MarketWebSocketHub) -> FastAPI:
    """One uvicorn worker: the market socket route and its hub."""
    app = FastAPI()
    app.include_router(ws_market.router)
    app.state.market_ws_hub = hub
    return app


async def _lead_and_publish(store: RedisMarketStateStore, snapshot: MarketSnapshot) -> None:
    assert await store.try_lead("leader-token") is True
    assert await store.publish_if_owner("leader-token", snapshot) is True


@pytest.fixture
def provider_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolated provider L1 so ``adopt_snapshot`` never leaks into other tests."""
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_EXTERNAL_SYNC", 0.0)
    monkeypatch.setattr(Provider, "_FX_STATE", (1668.8, 1581.1))
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: NOW + timedelta(seconds=10)))


@pytest.fixture
async def users(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, uuid.UUID]:
    ids = {"alice": uuid.uuid4(), "bob": uuid.uuid4(), "carol": uuid.uuid4()}
    async with session_factory() as session:
        for name, user_id in ids.items():
            session.add(
                UserModel(
                    id=user_id,
                    email=f"{name}.ws@investai.internal",
                    hashed_password="not-a-real-hash",
                    full_name=name.title(),
                    role=UserRole.TRADER,
                    is_active=name != "carol",
                )
            )
        await session.commit()
    return ids


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


HubFactory = Callable[..., MarketWebSocketHub]


@pytest.fixture
async def redis_hubs(
    server: fakeredis.FakeServer, provider_state: None
) -> AsyncGenerator[HubFactory, None]:
    """Builds started hubs over one fake Redis (one per simulated worker); stops them all."""
    hubs: list[MarketWebSocketHub] = []
    clients: list[fakeredis.FakeAsyncRedis] = []

    def build(limits: WsLimits = FAST, db: int = 0) -> MarketWebSocketHub:
        client = fakeredis.FakeAsyncRedis(server=server, db=db)
        clients.append(client)
        hub = MarketWebSocketHub(
            RedisMarketStateStore(client),
            limits=limits,
            redis_client=client,
            pubsub_client_factory=lambda: fakeredis.FakeAsyncRedis(server=server, db=db),
            backoff_min_seconds=0.02,
            backoff_max_seconds=0.05,
        )
        hubs.append(hub)
        return hub

    yield build
    for hub in hubs:
        await hub.stop()
    for client in clients:
        await client.aclose()


async def _started(hub: MarketWebSocketHub) -> MarketWebSocketHub:
    await hub.start()
    await hub.wait_subscribed(timeout=2.0)
    return hub


async def _wait_for_latest(hub: MarketWebSocketHub, expected: MarketSnapshot) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if hub.latest is not None and hub.latest[0] == expected:
            return
        await asyncio.sleep(0.01)
    pytest.fail("the hub never adopted the expected snapshot")


@pytest.fixture
async def memory_hub(provider_state: None) -> AsyncGenerator[MarketWebSocketHub, None]:
    hub = MarketWebSocketHub(InMemoryMarketStateStore(), limits=FAST)
    await hub.start()
    yield hub
    await hub.stop()


async def _open(app: FastAPI, token: str | None = None, **kwargs: object) -> AsgiWebSocket:
    ws = AsgiWebSocket(app, **kwargs)  # type: ignore[arg-type]
    await ws.connect()
    if token is not None:
        await ws.authenticate(token)
    return ws


async def _expect_close(ws: AsgiWebSocket, code: int, error: str | None = None) -> None:
    frames = await ws.receive_until_closed()
    assert ws.close_code == code
    if error is not None:
        assert frames and frames[-1]["type"] == "error"
        assert frames[-1]["data"] == {"code": error}


# ---------------------------------------------------------------------------------------------
# Publication through the fenced Lua script
# ---------------------------------------------------------------------------------------------


class TestMemoryStoreCallback:
    async def test_memory_store_notifies_its_publish_callback(self) -> None:
        received: list[MarketSnapshot] = []
        store = InMemoryMarketStateStore(on_publish=received.append)

        assert await store.publish_if_owner("any", _snapshot()) is True

        assert received == [_snapshot()]


class TestAdoptSnapshot:
    async def test_adopts_only_newer_snapshots(self, provider_state: None) -> None:
        assert Provider.adopt_snapshot(_snapshot(price=7000.0)) is True
        assert Provider.adopt_snapshot(_snapshot(price=6000.0)) is False
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7000.0

        newer = _snapshot(price=7100.0, generated_at=NOW + timedelta(seconds=5))
        assert Provider.adopt_snapshot(newer) is True
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7100.0


class TestSettings:
    def test_wildcard_origin_fails_startup(self) -> None:
        with pytest.raises(ValidationError):
            Settings(WS_ALLOWED_ORIGINS="http://localhost:5173,*")

    def test_origins_parse_from_a_comma_separated_value(self) -> None:
        settings = Settings(WS_ALLOWED_ORIGINS="https://a.example, https://b.example")
        assert settings.WS_ALLOWED_ORIGINS == ["https://a.example", "https://b.example"]


# ---------------------------------------------------------------------------------------------
# Handshake and authentication
# ---------------------------------------------------------------------------------------------


class TestAuthentication:
    async def test_valid_auth_gets_auth_ok_then_the_hub_snapshot(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
    ) -> None:
        memory_hub.publish_local(_snapshot())
        ws = await _open(_app(memory_hub), _token(users["alice"]))

        ok = await ws.receive_json()
        assert ok["v"] == 1 and ok["type"] == "auth.ok"
        assert datetime.fromisoformat(ok["data"]["exp"]) > datetime.now(UTC)
        assert datetime.fromisoformat(ok["ts"]).tzinfo is not None

        frame = await ws.receive_json()
        assert frame["type"] == "market.snapshot"
        data = frame["data"]
        assert data["generated_at"] == NOW.isoformat()
        assert data["real_prices"]["GGAL"]["price"] == 7000.0
        assert data["quotes"]["GGAL"]["base_price"] == 7000.0
        assert data["fx"] == {"ccl": 1700.5, "mep": 1650.25}
        assert "data_freshness" in data["freshness"]
        await ws.disconnect()

    async def test_without_a_snapshot_the_client_gets_only_auth_ok(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))

        assert (await ws.receive_json())["type"] == "auth.ok"
        with pytest.raises(TimeoutError):
            await ws.receive_json(timeout=0.2)
        await ws.disconnect()

    async def test_auth_timeout_closes_with_4401(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub))

        await _expect_close(ws, 4401, "AUTH_REQUIRED")

    async def test_first_message_other_than_auth_closes_with_4401(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub))
        await ws.send_json({"type": "pong"})

        await _expect_close(ws, 4401, "AUTH_REQUIRED")

    @pytest.mark.parametrize(
        ("token_factory", "error"),
        [
            (lambda uid: "not-a-jwt", "AUTH_FAILED"),
            (lambda uid: _token(uid, minutes=-5), "TOKEN_EXPIRED"),
            (lambda uid: create_refresh_token(uid, UserRole.TRADER), "AUTH_FAILED"),
            (lambda uid: _token(uuid.uuid4()), "AUTH_FAILED"),
        ],
        ids=["garbage", "expired", "refresh-type", "unknown-user"],
    )
    async def test_rejected_tokens_close_with_4401(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        token_factory: Callable[[uuid.UUID], str],
        error: str,
    ) -> None:
        ws = await _open(_app(memory_hub), token_factory(users["alice"]))

        await _expect_close(ws, 4401, error)

    async def test_inactive_user_closes_with_4403(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["carol"]))

        await _expect_close(ws, 4403, "AUTH_FAILED")

    async def test_disallowed_origin_is_rejected_in_the_handshake(
        self,
        memory_hub: MarketWebSocketHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Independent from any local .env value.
        monkeypatch.setattr(ws_market.settings, "WS_ALLOWED_ORIGINS", [ALLOWED_ORIGIN])
        with pytest.raises(HandshakeRejected):
            await _open(_app(memory_hub), origin="https://evil.example")

    async def test_missing_origin_is_accepted(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))

        assert (await ws.receive_json())["type"] == "auth.ok"
        await ws.disconnect()

    async def test_allowed_origin_is_accepted(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Independent from any local .env value.
        monkeypatch.setattr(ws_market.settings, "WS_ALLOWED_ORIGINS", [ALLOWED_ORIGIN])
        ws = await _open(_app(memory_hub), _token(users["alice"]), origin=ALLOWED_ORIGIN)

        assert (await ws.receive_json())["type"] == "auth.ok"
        await ws.disconnect()

    async def test_the_token_never_reaches_the_logs(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        good = _token(users["alice"])
        expired = _token(users["alice"], minutes=-5)

        ws = await _open(_app(memory_hub), good)
        await ws.receive_json()
        await ws.authenticate(_token(users["alice"], minutes=60))
        await ws.disconnect()
        rejected = await _open(_app(memory_hub), expired)
        await _expect_close(rejected, 4401)

        for token in (good, expired):
            assert token not in caplog.text
            assert token.split(".")[1] not in caplog.text


class TestTokenLifetime:
    async def test_open_socket_closes_when_the_token_expires(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"], minutes=2 / 60))
        ok = await ws.receive_json()
        exp = datetime.fromisoformat(ok["data"]["exp"]).timestamp()

        await _expect_close(ws, 4401, "TOKEN_EXPIRED")

        assert time.time() >= exp - 0.05
        assert time.time() <= exp + 0.5

    async def test_renewal_extends_the_lifetime(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"], minutes=2 / 60))
        await ws.receive_json()

        await ws.authenticate(_token(users["alice"], minutes=30))
        renewed = await ws.receive_json()
        assert renewed["type"] == "auth.ok"

        with pytest.raises(TimeoutError):
            await ws.receive_json(timeout=2.5)
        await ws.disconnect()

    async def test_renewal_for_another_subject_closes(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()

        await ws.authenticate(_token(users["bob"], minutes=60))

        await _expect_close(ws, 4401, "AUTH_FAILED")

    async def test_renewal_without_a_later_exp_closes(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"], minutes=60))
        await ws.receive_json()

        await ws.authenticate(_token(users["alice"], minutes=10))

        await _expect_close(ws, 4401, "AUTH_FAILED")

    async def test_renewal_of_a_deactivated_user_closes_with_4403(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()
        async with session_factory() as session:
            await session.execute(
                update(UserModel).where(UserModel.id == users["alice"]).values(is_active=False)
            )
            await session.commit()

        await ws.authenticate(_token(users["alice"], minutes=60))

        await _expect_close(ws, 4403, "AUTH_FAILED")


# ---------------------------------------------------------------------------------------------
# Limits, backpressure and cleanup
# ---------------------------------------------------------------------------------------------


class TestLimits:
    async def test_sixth_connection_across_two_workers_closes_with_4429(
        self,
        redis_hubs: HubFactory,
        users: dict[str, uuid.UUID],
        server: fakeredis.FakeServer,
    ) -> None:
        worker_a = _app(await _started(redis_hubs()))
        worker_b = _app(await _started(redis_hubs()))
        token = _token(users["alice"])
        sockets = []
        for index in range(5):
            ws = await _open(worker_a if index % 2 else worker_b, token)
            assert (await ws.receive_json())["type"] == "auth.ok"
            sockets.append(ws)

        sixth = await _open(worker_a, token)
        await _expect_close(sixth, 4429, "TOO_MANY_CONNECTIONS")

        other_user = await _open(worker_b, _token(users["bob"]))
        assert (await other_user.receive_json())["type"] == "auth.ok"

        await sockets.pop().disconnect()
        replacement = await _open(worker_a, token)
        assert (await replacement.receive_json())["type"] == "auth.ok"

        for ws in [*sockets, replacement, other_user]:
            await ws.disconnect()
        raw = fakeredis.FakeAsyncRedis(server=server)
        assert await raw.zcard(conns_key(str(users["alice"]))) == 0
        await raw.aclose()

    async def test_memory_mode_counts_connections_locally(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        app = _app(memory_hub)
        token = _token(users["alice"])
        sockets = []
        # One at a time: the PostgreSQL harness shares a single connection (ADR-0007).
        for _ in range(5):
            ws = await _open(app, token)
            assert (await ws.receive_json())["type"] == "auth.ok"
            sockets.append(ws)

        sixth = await _open(app, token)
        await _expect_close(sixth, 4429, "TOO_MANY_CONNECTIONS")
        for ws in sockets:
            await ws.disconnect()

    async def test_worker_limit_counts_unauthenticated_sockets(
        self, provider_state: None, users: dict[str, uuid.UUID]
    ) -> None:
        limits = replace(FAST, max_connections_per_worker=2, auth_timeout_seconds=2.0)
        hub = MarketWebSocketHub(InMemoryMarketStateStore(), limits=limits)
        await hub.start()
        app = _app(hub)
        pending = [await _open(app), await _open(app)]

        with pytest.raises(HandshakeRejected):
            await _open(app, _token(users["alice"]))

        for ws in pending:
            await ws.disconnect()
        late = await _open(app, _token(users["alice"]))
        assert (await late.receive_json())["type"] == "auth.ok"
        await late.disconnect()
        await hub.stop()

    async def test_oversized_message_closes_with_1009(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()

        await ws.send_text("x" * 4097)

        await _expect_close(ws, 1009, "MESSAGE_TOO_LARGE")

    async def test_invalid_message_closes_with_1008(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()

        await ws.send_text("{not json")

        await _expect_close(ws, 1008, "INVALID_MESSAGE")

    @pytest.mark.parametrize(
        ("raw", "code"),
        [
            ("[" * 4000, "AUTH_REQUIRED"),
            ('{"type":"auth","token":"\\ud800"}', "AUTH_FAILED"),
        ],
        ids=["deeply-nested-json", "lone-surrogate-token"],
    )
    async def test_hostile_first_message_is_rejected_without_an_internal_error(
        self,
        memory_hub: MarketWebSocketHub,
        caplog: pytest.LogCaptureFixture,
        raw: str,
        code: str,
    ) -> None:
        ws = await _open(_app(memory_hub))

        await ws.send_text(raw)

        await _expect_close(ws, 4401, code)
        assert "ws_market_session_failed" not in caplog.text

    async def test_message_burst_closes_with_1008(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()

        for _ in range(11):
            await ws.send_json({"type": "pong"})

        await _expect_close(ws, 1008, "RATE_LIMITED")

    async def test_slow_consumer_is_dropped_without_delaying_the_others(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        app = _app(memory_hub)
        fast = await _open(app, _token(users["alice"]))
        assert (await fast.receive_json())["type"] == "auth.ok"
        slow = AsgiWebSocket(app, stall_after=1)
        await slow.connect()
        await slow.authenticate(_token(users["bob"]))
        await asyncio.sleep(0.2)  # the slow socket's auth.ok goes out before it stalls

        started = time.monotonic()
        memory_hub.publish_local(_snapshot())
        frame = await fast.receive_json()
        assert frame["type"] == "market.snapshot"
        assert time.monotonic() - started < 0.1

        await slow.wait_finished(timeout=2.0)
        assert memory_hub.active_connections == 1
        await fast.disconnect()

    async def test_snapshots_conflate_in_a_two_slot_queue(
        self, memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
    ) -> None:
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()

        for second in range(5):
            memory_hub.publish_local(_snapshot(generated_at=NOW + timedelta(seconds=second)))

        received = []
        with pytest.raises(TimeoutError):
            while True:
                received.append((await ws.receive_json(timeout=0.3))["data"]["generated_at"])
        assert len(received) <= 2
        assert received[-1] == (NOW + timedelta(seconds=4)).isoformat()
        await ws.disconnect()


class TestHeartbeat:
    async def test_silent_client_closes_with_4408(
        self, provider_state: None, users: dict[str, uuid.UUID]
    ) -> None:
        limits = replace(FAST, ping_interval_seconds=0.1, idle_timeout_seconds=0.35)
        hub = MarketWebSocketHub(InMemoryMarketStateStore(), limits=limits)
        await hub.start()
        ws = await _open(_app(hub), _token(users["alice"]))

        frames = await ws.receive_until_closed(timeout=2.0)

        assert ws.close_code == 4408
        assert any(frame["type"] == "ping" for frame in frames)
        assert hub.active_connections == 0
        await hub.stop()

    async def test_pong_keeps_the_socket_open(
        self, provider_state: None, users: dict[str, uuid.UUID]
    ) -> None:
        limits = replace(FAST, ping_interval_seconds=0.1, idle_timeout_seconds=0.35)
        hub = MarketWebSocketHub(InMemoryMarketStateStore(), limits=limits)
        await hub.start()
        ws = await _open(_app(hub), _token(users["alice"]))
        await ws.receive_json()

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            frame = await ws.receive_json(timeout=0.5)
            if frame["type"] == "ping":
                await ws.send_json({"type": "pong"})

        assert hub.active_connections == 1
        await ws.disconnect()
        await hub.stop()


# ---------------------------------------------------------------------------------------------
# Subscription, resync and lifecycle
# ---------------------------------------------------------------------------------------------


class TestSubscription:
    @pytest.mark.parametrize(
        ("url", "channel"),
        [
            ("redis://localhost:6379", "investai:market:events:0"),
            ("redis://localhost:6379/0", "investai:market:events:0"),
            ("redis://localhost:6379/11", "investai:market:events:11"),
            ("redis://localhost:6379?db=9", "investai:market:events:9"),
        ],
    )
    def test_publisher_and_subscriber_clients_derive_the_same_channel(
        self, url: str, channel: str
    ) -> None:
        assert market_events_channel(build_redis_client(url)) == channel
        assert market_events_channel(build_pubsub_client(url)) == channel

    async def test_one_subscription_per_hub_fans_out_to_every_client(
        self,
        redis_hubs: HubFactory,
        users: dict[str, uuid.UUID],
        server: fakeredis.FakeServer,
    ) -> None:
        hub = await _started(redis_hubs())
        app = _app(hub)
        sockets = []
        for name in ("alice", "bob"):
            for _ in range(3):
                ws = await _open(app, _token(users[name]))
                await ws.receive_json()
                sockets.append(ws)
        raw = fakeredis.FakeAsyncRedis(server=server)

        await _lead_and_publish(RedisMarketStateStore(raw), _snapshot())

        for ws in sockets:
            assert (await ws.receive_json())["data"]["generated_at"] == NOW.isoformat()
        assert hub.subscriptions == 1
        channel = market_events_channel(raw)
        assert dict(await raw.pubsub_numsub(channel)) == {channel.encode(): 1}
        for ws in sockets:
            await ws.disconnect()
        await raw.aclose()

    async def test_snapshot_from_another_database_is_not_adopted(
        self, redis_hubs: HubFactory, server: fakeredis.FakeServer
    ) -> None:
        # Redis Pub/Sub ignores the database number: two environments may share one server.
        hub = await _started(redis_hubs(db=11))
        foreign = fakeredis.FakeAsyncRedis(server=server, db=9)
        own = fakeredis.FakeAsyncRedis(server=server, db=11)

        await _lead_and_publish(RedisMarketStateStore(foreign), _snapshot(price=1.0))
        await asyncio.sleep(0.2)

        assert hub.latest is None
        assert Provider.real_price_snapshot() == {}

        await _lead_and_publish(RedisMarketStateStore(own), _snapshot())
        await _wait_for_latest(hub, _snapshot())
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7000.0
        await foreign.aclose()
        await own.aclose()

    async def test_older_snapshots_are_discarded(
        self,
        redis_hubs: HubFactory,
        users: dict[str, uuid.UUID],
        server: fakeredis.FakeServer,
    ) -> None:
        hub = await _started(redis_hubs())
        ws = await _open(_app(hub), _token(users["alice"]))
        await ws.receive_json()
        raw = fakeredis.FakeAsyncRedis(server=server)
        leader = RedisMarketStateStore(raw)

        await _lead_and_publish(leader, _snapshot(generated_at=NOW + timedelta(seconds=10)))
        assert (await ws.receive_json())["type"] == "market.snapshot"
        await _lead_and_publish(leader, _snapshot(generated_at=NOW))

        with pytest.raises(TimeoutError):
            await ws.receive_json(timeout=0.3)
        assert hub.latest is not None
        assert hub.latest[0].generated_at == NOW + timedelta(seconds=10)
        await ws.disconnect()
        await raw.aclose()

    async def test_resubscribes_and_resyncs_after_a_redis_outage(
        self,
        redis_hubs: HubFactory,
        users: dict[str, uuid.UUID],
        server: fakeredis.FakeServer,
    ) -> None:
        hub = await _started(redis_hubs())
        ws = await _open(_app(hub), _token(users["alice"]))
        await ws.receive_json()
        failures = hub.reconnects

        server.connected = False
        deadline = time.monotonic() + 2.0
        while hub.reconnects == failures and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert hub.reconnects > failures
        server.connected = True
        # Written while nobody listens: only the resync after SUBSCRIBE can deliver it.
        fakeredis.FakeRedis(server=server).set(SNAPSHOT_KEY, codec.encode_snapshot(_snapshot()))

        frame = await ws.receive_json(timeout=2.0)
        assert frame["data"]["generated_at"] == NOW.isoformat()
        assert Provider.real_price_snapshot()["GGAL"]["price"] == 7000.0
        await ws.disconnect()

    async def test_memory_mode_fans_out_without_sockets_to_redis(
        self, provider_state: None, users: dict[str, uuid.UUID]
    ) -> None:
        store = InMemoryMarketStateStore()
        hub = MarketWebSocketHub(store, limits=FAST)
        await hub.start()
        ws = await _open(_app(hub), _token(users["alice"]))
        await ws.receive_json()

        assert await store.publish_if_owner("leader", _snapshot()) is True

        assert (await ws.receive_json())["data"]["generated_at"] == NOW.isoformat()
        assert hub.subscriptions == 0
        await ws.disconnect()
        await hub.stop()

    async def test_stop_closes_every_socket_and_leaves_no_task(
        self, redis_hubs: HubFactory, users: dict[str, uuid.UUID]
    ) -> None:
        hub = await _started(redis_hubs())
        app = _app(hub)
        authed = await _open(app, _token(users["alice"]))
        await authed.receive_json()
        pending = await _open(app)

        await hub.stop()

        for ws in (authed, pending):
            await ws.receive_until_closed(timeout=2.0)
            assert ws.close_code == 1001
            await ws.wait_finished()
        current = asyncio.current_task()
        assert [task for task in asyncio.all_tasks() if task is not current] == []
        assert hub.active_connections == 0

    async def test_main_app_mounts_the_route(self) -> None:
        from app.main import app

        # Without the lifespan there is no hub: the endpoint answers 1013, an unknown path 1000.
        with pytest.raises(HandshakeRejected) as mounted:
            await _open(app)
        with pytest.raises(HandshakeRejected) as unknown:
            await _open(app, path="/ws/unknown")
        assert (mounted.value.code, unknown.value.code) == (1013, 1000)


async def test_unregistered_sockets_leave_no_lease(
    redis_hubs: HubFactory, users: dict[str, uuid.UUID], server: fakeredis.FakeServer
) -> None:
    hub = await _started(redis_hubs())
    ws = await _open(_app(hub), _token(users["alice"]))
    await ws.receive_json()
    raw = fakeredis.FakeAsyncRedis(server=server)
    assert await raw.zcard(conns_key(str(users["alice"]))) == 1

    await ws.disconnect()

    assert await raw.zcard(conns_key(str(users["alice"]))) == 0
    assert hub.active_connections == 0
    await raw.aclose()


async def test_closed_socket_is_never_written_again(
    memory_hub: MarketWebSocketHub, users: dict[str, uuid.UUID]
) -> None:
    ws = await _open(_app(memory_hub), _token(users["alice"]))
    await ws.receive_json()
    await ws.disconnect()

    memory_hub.publish_local(_snapshot())

    with pytest.raises((TimeoutError, ServerClosed)):
        await ws.receive_json(timeout=0.2)


# ---------------------------------------------------------------------------------------------
# L-09 Tanda 3: cedear_gaps and sessions in snapshot_frame & closed-BYMA WS updates
# ---------------------------------------------------------------------------------------------


def _closed_byma_cedear_snapshot(
    *,
    generated_at: datetime,
    us_price: float = 141.83,
    ccl: float = 1751.30,
) -> MarketSnapshot:
    byma_obs = datetime(2026, 12, 22, 21, 25, tzinfo=UTC)  # 18:25 ART (close 18:00 + 25m)
    us_mt = datetime(2026, 12, 22, 21, 55, tzinfo=UTC)  # 16:55 ET (POST_MARKET, > BYMA close)
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=byma_obs,
        real_prices={
            "NVDA": {
                "price": 10370.0,
                "previous_close": 10300.0,
                "source": "YAHOO_LIVE",
                "observed_at": byma_obs.isoformat(),
                "session_date": "2026-12-22",
            }
        },
        quotes={
            "NVDA": {
                "name": "NVIDIA Corp. (CEDEAR 24:1)",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "base_price": 10370.0,
                "open_price": 10320.0,
                "previous_close": 10300.0,
                "high_price": 10410.0,
                "low_price": 10290.0,
                "volume_shares": 410000,
            }
        },
        session_open={"NVDA": 10320.0},
        fx=(ccl, 1700.0),
        fx_last_update_at=generated_at - timedelta(seconds=15),
        last_real_update_at=byma_obs,
        us_prices={
            "NVDA": {
                "price": us_price,
                "market_time": us_mt.isoformat(),
                "observed_at": (generated_at - timedelta(seconds=10)).isoformat(),
                "session": "POST_MARKET",
                "source": "YAHOO_US_LIVE",
            }
        },
    )


class TestWsCedearGapsAndSessions:
    async def test_snapshot_frame_includes_cedear_gaps_sessions_and_json_numbers(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.infrastructure.realtime import ws_frames

        assert ws_frames.PROTOCOL_VERSION == 1
        t_closed = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)  # 19:00 ART (BYMA CLOSED)
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t_closed))
        monkeypatch.setattr(Provider, "_US_PRICES", {})

        memory_hub.publish_local(_closed_byma_cedear_snapshot(generated_at=t_closed))
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()  # auth.ok

        frame = await ws.receive_json()
        assert frame["v"] == 1
        assert frame["type"] == "market.snapshot"
        data = frame["data"]
        assert set(data["sessions"].keys()) == {
            "BYMA_EQUITY",
            "BYMA_FIXED_INCOME",
            "US_EQUITIES_23X5",
        }
        assert data["sessions"]["BYMA_EQUITY"] == {
            "state": "CLOSED",
            "is_trading_active": False,
        }
        assert data["sessions"]["US_EQUITIES_23X5"]["state"] == "POST_MARKET"
        assert "cedear_gaps" in data
        nvda_gap = data["cedear_gaps"]["NVDA"]
        assert nvda_gap["gap_reason"] is None
        assert nvda_gap["theoretical_price_ars"] == 10349.45
        assert nvda_gap["gap_nominal_ars"] == -20.55
        assert nvda_gap["gap_pct"] == -0.2
        assert isinstance(nvda_gap["theoretical_price_ars"], int | float)
        assert not isinstance(nvda_gap["theoretical_price_ars"], bool)
        assert isinstance(nvda_gap["gap_pct"], int | float)
        assert not isinstance(nvda_gap["gap_pct"], bool)
        assert data["quotes"]["NVDA"]["volume_shares"] == 410000
        assert data["quotes"]["NVDA"]["high_price"] == 10410.0
        assert data["quotes"]["NVDA"]["low_price"] == 10290.0
        await ws.disconnect()

    async def test_hub_broadcasts_updated_gap_when_us_price_or_ccl_changes_with_byma_closed(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        t0 = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t0))
        monkeypatch.setattr(Provider, "_US_PRICES", {})

        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()  # auth.ok

        assert memory_hub.publish_local(_closed_byma_cedear_snapshot(generated_at=t0)) is True
        f1 = await ws.receive_json()
        gap1 = f1["data"]["cedear_gaps"]["NVDA"]["gap_pct"]
        assert gap1 == -0.2

        # US price moves while BYMA quote stays identical -> hub MUST NOT omit frame
        t1 = t0 + timedelta(seconds=60)
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t1))
        assert (
            memory_hub.publish_local(_closed_byma_cedear_snapshot(generated_at=t1, us_price=145.0))
            is True
        )
        f2 = await ws.receive_json()
        gap2 = f2["data"]["cedear_gaps"]["NVDA"]["gap_pct"]
        assert gap2 is not None and gap2 > gap1

        # CCL moves while BYMA quote and US price stay identical -> hub MUST emit frame
        t2 = t1 + timedelta(seconds=60)
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t2))
        assert (
            memory_hub.publish_local(
                _closed_byma_cedear_snapshot(generated_at=t2, us_price=145.0, ccl=1800.0)
            )
            is True
        )
        f3 = await ws.receive_json()
        gap3 = f3["data"]["cedear_gaps"]["NVDA"]["gap_pct"]
        assert gap3 is not None and gap3 > gap2
        await ws.disconnect()

    async def test_snapshot_frame_omits_cedear_gaps_and_logs_on_calculator_error(
        self,
        memory_hub: MarketWebSocketHub,
        users: dict[str, uuid.UUID],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        t0 = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
        monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t0))
        monkeypatch.setattr(Provider, "_US_PRICES", {})

        def broken_gaps(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise RuntimeError("boom gap calculator")

        monkeypatch.setattr(Provider, "compute_cedear_gaps_for_snapshot", broken_gaps)
        caplog.set_level(logging.ERROR)

        memory_hub.publish_local(_closed_byma_cedear_snapshot(generated_at=t0))
        ws = await _open(_app(memory_hub), _token(users["alice"]))
        await ws.receive_json()  # auth.ok

        frame = await ws.receive_json()
        assert frame["type"] == "market.snapshot"
        assert "cedear_gaps" not in frame["data"]
        assert "sessions" in frame["data"]
        assert "boom gap calculator" in caplog.text
        await ws.disconnect()


# ---------------------------------------------------------------------------------------------
# Real Redis (TEST_REDIS_URL): the production clients, Lua script and Pub/Sub
# ---------------------------------------------------------------------------------------------

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL") or ""


@pytest.mark.redis_real
class TestRealRedis:
    @pytest.fixture
    async def real_hubs(self, provider_state: None) -> AsyncGenerator[HubFactory, None]:
        database = TEST_REDIS_URL.rstrip("/").rsplit("/", 1)[-1]
        if not database.isdigit() or database == "0":
            pytest.fail("TEST_REDIS_URL must select a non-zero Redis database, e.g. /15")
        admin = build_redis_client(TEST_REDIS_URL)
        await admin.flushdb()
        hubs: list[MarketWebSocketHub] = []
        clients = [admin]

        def build(limits: WsLimits = FAST, url: str = TEST_REDIS_URL) -> MarketWebSocketHub:
            client = build_redis_client(url)
            clients.append(client)
            hub = MarketWebSocketHub(
                RedisMarketStateStore(client),
                limits=limits,
                redis_client=client,
                pubsub_client_factory=partial(build_pubsub_client, url),
            )
            hubs.append(hub)
            return hub

        yield build
        for hub in hubs:
            await hub.stop()
        await admin.flushdb()
        for client in clients:
            await client.aclose()

    async def test_two_workers_share_the_limit_and_the_broadcast(
        self, real_hubs: HubFactory, users: dict[str, uuid.UUID]
    ) -> None:
        worker_a = _app(await _started(real_hubs()))
        worker_b = _app(await _started(real_hubs()))
        alice = _token(users["alice"])
        sockets = []
        for index in range(5):
            ws = await _open(worker_a if index % 2 else worker_b, alice)
            assert (await ws.receive_json())["type"] == "auth.ok"
            sockets.append(ws)
        sixth = await _open(worker_a, alice)
        await _expect_close(sixth, 4429, "TOO_MANY_CONNECTIONS")
        bob = await _open(worker_b, _token(users["bob"]))
        assert (await bob.receive_json())["type"] == "auth.ok"
        sockets.append(bob)

        publisher = build_redis_client(TEST_REDIS_URL)
        channel = market_events_channel(publisher)
        assert dict(await publisher.pubsub_numsub(channel)) == {channel.encode(): 2}
        await _lead_and_publish(RedisMarketStateStore(publisher), _snapshot())

        for ws in sockets:
            assert (await ws.receive_json())["data"]["generated_at"] == NOW.isoformat()
        for ws in sockets:
            await ws.disconnect()
        assert await publisher.zcard(conns_key(str(users["alice"]))) == 0
        assert await publisher.zcard(conns_key(str(users["bob"]))) == 0
        await publisher.aclose()

    async def test_snapshot_from_another_database_is_not_adopted(
        self, real_hubs: HubFactory
    ) -> None:
        base, database = TEST_REDIS_URL.rstrip("/").rsplit("/", 1)
        # The hub only reads the neighbour database, so nothing is written outside the test one.
        neighbour = int(database) - 1 or 2
        own_hub = await _started(real_hubs())
        other_hub = await _started(real_hubs(url=f"{base}/{neighbour}"))
        publisher = build_redis_client(TEST_REDIS_URL)
        published = _snapshot()

        await _lead_and_publish(RedisMarketStateStore(publisher), published)
        await _wait_for_latest(own_hub, published)
        await asyncio.sleep(0.2)

        assert other_hub.latest is None or other_hub.latest[0] != published
        await publisher.aclose()
