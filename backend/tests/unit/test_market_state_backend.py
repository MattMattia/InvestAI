"""
Explicit market state backend and its startup rules (L-05, T-1.2.5, D3).

``memory`` is one process only, so more than one uvicorn worker fails startup in any
environment. ``redis`` demands a PING at startup; there is no silent fallback to ``memory``.
"""

from __future__ import annotations

import fakeredis
import pytest
from app.core.config import Settings
from app.infrastructure.cache import redis_market_state
from app.infrastructure.cache.redis_market_state import (
    InMemoryMarketStateStore,
    RedisMarketStateStore,
    open_market_state,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)


class TestSettings:
    def test_memory_is_the_default_single_worker_mode(self) -> None:
        settings = Settings(_env_file=None)
        assert settings.MARKET_STATE_BACKEND == "memory"
        assert settings.WEB_CONCURRENCY == 1

    @pytest.mark.parametrize("environment", ["development", "test", "production"])
    def test_memory_with_several_workers_fails_in_any_environment(self, environment: str) -> None:
        with pytest.raises(ValidationError, match="MARKET_STATE_BACKEND"):
            Settings(
                _env_file=None,
                ENVIRONMENT=environment,
                MARKET_STATE_BACKEND="memory",
                WEB_CONCURRENCY=2,
            )

    def test_redis_allows_several_workers(self) -> None:
        settings = Settings(_env_file=None, MARKET_STATE_BACKEND="redis", WEB_CONCURRENCY=4)
        assert settings.WEB_CONCURRENCY == 4

    def test_unknown_backend_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, MARKET_STATE_BACKEND="memcached")


class TestOpenMarketState:
    async def test_memory_backend_needs_no_redis(self) -> None:
        store, client = await open_market_state("memory", "redis://127.0.0.1:1/0")
        assert isinstance(store, InMemoryMarketStateStore)
        assert client is None

    async def test_redis_backend_pings_and_shares(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = fakeredis.FakeServer()
        monkeypatch.setattr(
            redis_market_state,
            "build_redis_client",
            lambda _url: fakeredis.FakeAsyncRedis(server=server),
        )
        store, client = await open_market_state("redis", "redis://redis:6379/0")
        try:
            assert isinstance(store, RedisMarketStateStore)
            assert store.shared is True
        finally:
            assert client is not None
            await client.aclose()

    async def test_redis_backend_without_redis_fails_startup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = fakeredis.FakeServer()
        server.connected = False
        monkeypatch.setattr(
            redis_market_state,
            "build_redis_client",
            lambda _url: fakeredis.FakeAsyncRedis(server=server),
        )
        with pytest.raises(RuntimeError, match="PING"):
            await open_market_state("redis", "redis://redis:6379/0", ping_delay_seconds=0.0)
