"""
Integration tests for persist_cached_market_prices against real PostgreSQL 16 and Redis 7
(L-05, T-1.2.6). Reuses conftest's shared test_engine / session_factory (ADR-0007).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.core.database import MARKET_PRICE_SYNC_LOCK_KEY
from app.core.security import get_password_hash
from app.domain.ports.market_state_store import MarketSnapshot
from app.infrastructure.cache.codec import encode_snapshot
from app.infrastructure.cache.redis_market_state import SNAPSHOT_KEY
from app.infrastructure.tasks.dependencies import get_task_db_session, get_task_redis
from app.infrastructure.tasks.idempotency import idempotency_key
from app.infrastructure.tasks.market_tasks import persist_cached_market_prices
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from taskiq import InMemoryBroker

pytestmark = [pytest.mark.integration, pytest.mark.postgres_only, pytest.mark.redis_real]

TASK_NAME = "persist_cached_market_prices"


def _redis_client() -> Redis:
    return Redis.from_url(
        os.environ["TEST_REDIS_URL"],
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )


async def _seed_holding(
    session_factory: async_sessionmaker[AsyncSession], ticker: str, initial_price: Decimal
) -> int:
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker=ticker,
                name=f"{ticker} Test Asset",
                asset_type="STOCK",
                currency="ARS",
                metrics_payload={"current_price": float(initial_price)},
            )
        )
        user = UserModel(
            email=f"tiq_{uuid.uuid4().hex[:10]}@investai.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            full_name="Taskiq Worker Owner",
            role=UserRole.TRADER,
            is_active=True,
        )
        session.add(user)
        await session.flush()
        portfolio = PortfolioModel(user_id=str(user.id), name="Taskiq Portfolio")
        session.add(portfolio)
        await session.flush()
        holding = HoldingModel(
            portfolio_id=portfolio.id,
            asset_ticker=ticker,
            quantity=Decimal("10"),
            average_buy_price=Decimal("90"),
            current_price=initial_price,
        )
        session.add(holding)
        await session.commit()
        return holding.id


def _build_snapshot(ticker: str, price: float, generated_at: datetime) -> MarketSnapshot:
    iso = generated_at.isoformat()
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=generated_at,
        real_prices={
            ticker: {
                "price": price,
                "previous_close": 100.0,
                "source": "YAHOO_LIVE",
                "observed_at": iso,
            }
        },
        quotes={},
        session_open={},
        fx=(1200.0, 1150.0),
        fx_last_update_at=generated_at,
        last_real_update_at=generated_at,
    )


async def _run_task(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
) -> Any:
    broker = InMemoryBroker()

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    async def _override_redis() -> AsyncGenerator[Redis, None]:
        yield redis_client

    broker.dependency_overrides[get_task_db_session] = _override_db
    broker.dependency_overrides[get_task_redis] = _override_redis
    registered = broker.register_task(persist_cached_market_prices.original_func)
    result = await (await registered.kiq()).wait_result()
    assert not result.is_err, result.error
    return result.return_value


async def test_persist_cached_market_prices_is_idempotent_on_postgres_and_redis(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ticker = f"TIQ{uuid.uuid4().hex[:6].upper()}"
    holding_id = await _seed_holding(session_factory, ticker, Decimal("100"))
    generated_at = datetime(2026, 12, 18, 15, 0, 0, tzinfo=UTC)
    snapshot = _build_snapshot(ticker, 115.25, generated_at)
    dedup_key = idempotency_key(TASK_NAME, generated_at.isoformat())

    redis_client = _redis_client()
    try:
        await redis_client.set(SNAPSHOT_KEY, encode_snapshot(snapshot), ex=60)

        first = await _run_task(session_factory, redis_client)
        assert first == 1
        assert await redis_client.get(dedup_key) == b"done"

        async with session_factory() as session:
            holding = (
                await session.execute(select(HoldingModel).where(HoldingModel.id == holding_id))
            ).scalar_one()
            asset = await session.get(AssetModel, ticker)
            assert holding.current_price == Decimal("115.25000000")
            assert asset is not None
            assert (asset.metrics_payload or {})["current_price"] == 115.25

        # Second run hits Redis dedup -> 0 written
        second = await _run_task(session_factory, redis_client)
        assert second == 0

        # Simulate Redis dedup loss between commit and redelivery -> SQL still writes 0
        await redis_client.delete(dedup_key)
        third = await _run_task(session_factory, redis_client)
        assert third == 0

        async with session_factory() as session:
            holding = (
                await session.execute(select(HoldingModel).where(HoldingModel.id == holding_id))
            ).scalar_one()
            assert holding.current_price == Decimal("115.25000000")
    finally:
        await redis_client.delete(SNAPSHOT_KEY, dedup_key)
        await redis_client.aclose()


async def test_persist_cached_market_prices_skips_when_writer_slot_is_occupied(
    test_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ticker = f"TIQ{uuid.uuid4().hex[:6].upper()}"
    holding_id = await _seed_holding(session_factory, ticker, Decimal("100"))
    generated_at = datetime(2026, 12, 18, 15, 5, 0, tzinfo=UTC)
    snapshot = _build_snapshot(ticker, 121.5, generated_at)
    dedup_key = idempotency_key(TASK_NAME, generated_at.isoformat())

    redis_client = _redis_client()
    try:
        await redis_client.set(SNAPSHOT_KEY, encode_snapshot(snapshot), ex=60)

        async with test_engine.begin() as blocker:
            locked = await blocker.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": MARKET_PRICE_SYNC_LOCK_KEY},
            )
            assert bool(locked.scalar_one()) is True

            skipped = await _run_task(session_factory, redis_client)
            assert skipped == 0
            assert await redis_client.get(dedup_key) is None

            async with session_factory() as session:
                holding = (
                    await session.execute(select(HoldingModel).where(HoldingModel.id == holding_id))
                ).scalar_one()
                assert holding.current_price == Decimal("100.00000000")

        # Once blocker releases the advisory lock, the same snapshot persists cleanly
        written = await _run_task(session_factory, redis_client)
        assert written == 1

        async with session_factory() as session:
            holding = (
                await session.execute(select(HoldingModel).where(HoldingModel.id == holding_id))
            ).scalar_one()
            assert holding.current_price == Decimal("121.50000000")
    finally:
        await redis_client.delete(SNAPSHOT_KEY, dedup_key)
        await redis_client.aclose()
