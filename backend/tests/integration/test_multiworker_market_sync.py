"""
Two or more workers share consistent prices without duplicate PostgreSQL writes
(L-05, T-1.2.5, lot criterion).

Offline variant: every "worker" has its own Redis connection to one fakeredis ``FakeServer``,
its own coordinator and its own local view (L1), and persists through ``MarketPriceSync`` on the
test database (ADR-0007). Real variant (``redis_real`` + ``postgres_only``): two subprocesses
against ``TEST_REDIS_URL`` and ``TEST_DATABASE_URL`` with the same fake fetcher and assertions.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import app.models  # noqa: F401 - register ORM metadata
import fakeredis
import pytest
from app.core.security import get_password_hash
from app.domain.ports.market_state_store import MarketSnapshot, TickOutcome
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.infrastructure.cache import redis_market_state
from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator
from app.infrastructure.cache.redis_market_state import (
    LOCK_KEY,
    REFRESH_KEY,
    SNAPSHOT_KEY,
    RedisMarketStateStore,
)
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from app.services.market_price_sync import MarketPriceSync
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import TEST_DATABASE_URL
from tests.integration.multiworker_market_sync_worker import DOWNLOAD_COUNTER_KEY

pytestmark = pytest.mark.integration

BACKEND_DIR = Path(__file__).resolve().parents[2]
INTERVAL = timedelta(seconds=15)
WINDOW = timedelta(seconds=45)
START = datetime(2026, 12, 18, 13, 30, tzinfo=UTC)


def _ticker() -> str:
    return f"MW{uuid.uuid4().hex[:6].upper()}"


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


@dataclass
class Seeded:
    ticker: str
    user_id: Any
    portfolio_id: int
    holding_id: int


async def _seed_holding(factory: async_sessionmaker[AsyncSession], ticker: str) -> Seeded:
    async with factory() as session:
        session.add(
            AssetModel(
                ticker=ticker,
                name=f"{ticker} Test Asset",
                asset_type="STOCK",
                currency="ARS",
                metrics_payload={"current_price": 100.0},
            )
        )
        user = UserModel(
            email=f"mw_{uuid.uuid4().hex[:10]}@investai.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            full_name="Multiworker Owner",
            role=UserRole.TRADER,
            is_active=True,
        )
        session.add(user)
        await session.flush()
        portfolio = PortfolioModel(user_id=str(user.id), name="Multiworker Portfolio")
        session.add(portfolio)
        await session.flush()
        holding = HoldingModel(
            portfolio_id=portfolio.id,
            asset_ticker=ticker,
            quantity=Decimal("10"),
            average_buy_price=Decimal("90"),
            current_price=Decimal("100"),
        )
        session.add(holding)
        await session.commit()
        return Seeded(ticker, user.id, portfolio.id, holding.id)


async def _holding_price(factory: async_sessionmaker[AsyncSession], holding_id: int) -> Decimal:
    async with factory() as session:
        return (
            await session.execute(
                select(HoldingModel.current_price).where(HoldingModel.id == holding_id)
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# Offline workers over one fakeredis server
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def advance(self, delta: timedelta = INTERVAL) -> None:
        self.now += delta


class CountingFetcher:
    """Downloads at most once per shared 45 s window, like ``_download_quotes_if_due``."""

    def __init__(self, clock: FakeClock, ticker: str) -> None:
        self.clock = clock
        self.ticker = ticker
        self.downloads: list[tuple[str, datetime]] = []

    def build(self, worker: Worker) -> Any:
        async def fetch() -> MarketSnapshot:
            now = self.clock.now
            l1 = worker.l1
            last_sync = l1.last_external_sync_at if l1 is not None else None
            if last_sync is None or now - last_sync >= WINDOW:
                self.downloads.append((worker.name, now))
                price = 100.0 + len(self.downloads)
                last_sync = now
            else:
                price = float(l1.real_prices[self.ticker]["price"])
            snapshot = _snapshot(self.ticker, price, generated_at=now, last_sync=last_sync)
            worker.l1 = snapshot
            return snapshot

        return fetch


@dataclass
class PersistRecord:
    worker: str
    generated_at: datetime
    rows: int


@dataclass
class SpySink:
    price_sync: MarketPriceSync
    records: list[PersistRecord] = field(default_factory=list)

    def for_worker(self, worker: Worker) -> Any:
        async def sink(prices: dict[str, dict[str, Any]]) -> int:
            rows = await self.price_sync.persist(prices)
            assert worker.l1 is not None
            self.records.append(PersistRecord(worker.name, worker.l1.generated_at, rows))
            return rows

        return sink


class Worker:
    """One uvicorn worker: its own Redis connection, coordinator and local view (L1)."""

    def __init__(self, name: str, server: fakeredis.FakeServer, lease_ms: int) -> None:
        self.name = name
        self.client = fakeredis.FakeAsyncRedis(server=server)
        self.store = RedisMarketStateStore(self.client, lease_ms=lease_ms)
        self.coordinator = MarketSyncCoordinator(self.store, token=name)
        self.l1: MarketSnapshot | None = None

    async def follow(self) -> None:
        snapshot = await self.store.load_snapshot()
        if snapshot is not None and (
            self.l1 is None or snapshot.generated_at > self.l1.generated_at
        ):
            self.l1 = snapshot

    async def tick(self, fetcher: CountingFetcher, sink: SpySink) -> TickOutcome:
        return await self.coordinator.run_tick(
            fetch=fetcher.build(self), sink=sink.for_worker(self), on_follow=self.follow
        )


def _snapshot(
    ticker: str, price: float, *, generated_at: datetime, last_sync: datetime
) -> MarketSnapshot:
    return MarketSnapshot(
        generated_at=generated_at,
        last_external_sync_at=last_sync,
        real_prices={
            ticker: {
                "price": price,
                "previous_close": 100.0,
                "source": "YAHOO_LIVE",
                "observed_at": last_sync.isoformat(),
            }
        },
        quotes={
            ticker: {
                "name": f"{ticker} Test Asset",
                "asset_type": "STOCK",
                "currency": "ARS",
                "base_price": price,
                "open_price": 100.0,
                "previous_close": 100.0,
            }
        },
        session_open={ticker: 100.0},
        fx=(1668.8, 1581.1),
        fx_last_update_at=last_sync,
        last_real_update_at=last_sync,
    )


@pytest.fixture
async def workers() -> AsyncGenerator[list[Worker], None]:
    server = fakeredis.FakeServer()
    created = [Worker(name, server, lease_ms=45_000) for name in ("worker-a", "worker-b")]
    yield created
    for worker in created:
        await worker.client.aclose()


def _assert_single_writer_per_snapshot(records: list[PersistRecord]) -> None:
    writers: dict[datetime, set[str]] = defaultdict(set)
    writes: dict[datetime, int] = defaultdict(int)
    for record in records:
        writers[record.generated_at].add(record.worker)
        if record.rows > 0:
            writes[record.generated_at] += 1
    assert all(len(names) == 1 for names in writers.values()), writers
    assert all(count <= 1 for count in writes.values()), writes


class TestOfflineMultiworker:
    async def test_two_workers_share_prices_with_one_download_per_window_and_one_writer(
        self,
        workers: list[Worker],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ticker = _ticker()
        seeded = await _seed_holding(session_factory, ticker)
        clock = FakeClock()
        fetcher = CountingFetcher(clock, ticker)
        sink = SpySink(MarketPriceSync(session_factory))

        for _ in range(9):  # 9 ticks of 15 s = 3 windows of 45 s
            outcomes = [await worker.tick(fetcher, sink) for worker in workers]
            assert outcomes == [TickOutcome.LEADER, TickOutcome.FOLLOWER]
            # Both readers see the same cycle: same generated_at, real prices and FX.
            views = [w.l1 for w in workers]
            assert views[0] is not None and views[1] is not None
            assert views[0].generated_at == views[1].generated_at
            assert views[0].real_prices == views[1].real_prices
            assert views[0].fx == views[1].fx
            clock.advance()

        assert [when for _, when in fetcher.downloads] == [
            START,
            START + WINDOW,
            START + 2 * WINDOW,
        ]
        _assert_single_writer_per_snapshot(sink.records)
        assert sum(1 for r in sink.records if r.rows > 0) == 3
        assert await _holding_price(session_factory, seeded.holding_id) == Decimal("103")

        last = workers[0].l1
        assert last is not None
        assert await MarketPriceSync(session_factory).persist(dict(last.real_prices)) == 0

    async def test_follower_takes_over_when_the_leader_stops_renewing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        server = fakeredis.FakeServer()
        # Short lease for the worker that hangs; a long one for its successor.
        leader = Worker("worker-a", server, lease_ms=150)
        follower = Worker("worker-b", server, lease_ms=5_000)
        ticker = _ticker()
        seeded = await _seed_holding(session_factory, ticker)
        clock = FakeClock()
        fetcher = CountingFetcher(clock, ticker)
        sink = SpySink(MarketPriceSync(session_factory))
        try:
            assert await leader.tick(fetcher, sink) is TickOutcome.LEADER
            assert await follower.tick(fetcher, sink) is TickOutcome.FOLLOWER

            # The leader hangs: it stops ticking, so it stops renewing its lease.
            await asyncio.sleep(0.3)
            clock.advance()
            assert await follower.tick(fetcher, sink) is TickOutcome.LEADER
            # The new leader adopted the shared window: no second download inside it.
            assert [name for name, _ in fetcher.downloads] == ["worker-a"]

            clock.advance(WINDOW)
            assert await follower.tick(fetcher, sink) is TickOutcome.LEADER
            assert [name for name, _ in fetcher.downloads] == ["worker-a", "worker-b"]

            # The old leader wakes up as a follower and never writes again.
            assert await leader.tick(fetcher, sink) is TickOutcome.FOLLOWER
            assert leader.l1 == follower.l1
            _assert_single_writer_per_snapshot(sink.records)
            assert await _holding_price(session_factory, seeded.holding_id) == Decimal("102")
        finally:
            await leader.client.aclose()
            await follower.client.aclose()

    async def test_split_brain_leader_never_persists_after_losing_the_lease(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        server = fakeredis.FakeServer()
        stale, fresh = (Worker(n, server, lease_ms=150) for n in ("worker-a", "worker-b"))
        ticker = _ticker()
        seeded = await _seed_holding(session_factory, ticker)
        sink = SpySink(MarketPriceSync(session_factory))

        async def paused_fetch() -> MarketSnapshot:
            # A pause longer than the lease: the other worker leads and publishes meanwhile.
            await asyncio.sleep(0.3)
            clock_now = START + INTERVAL
            assert await fresh.coordinator.try_lead() is True
            assert await fresh.coordinator.publish_if_owner(
                _snapshot(ticker, 150.0, generated_at=clock_now, last_sync=clock_now)
            )
            return _snapshot(ticker, 999.0, generated_at=START, last_sync=START)

        try:
            outcome = await stale.coordinator.run_tick(
                fetch=paused_fetch, sink=sink.for_worker(stale), on_follow=stale.follow
            )
            assert outcome is TickOutcome.LOST_LEASE
            assert sink.records == []
            stored = await fresh.store.load_snapshot()
            assert stored is not None
            assert stored.real_prices[ticker]["price"] == 150.0
            assert await _holding_price(session_factory, seeded.holding_id) == Decimal("100")
        finally:
            await stale.client.aclose()
            await fresh.client.aclose()

    async def test_concurrent_workers_never_write_the_same_snapshot_twice(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        server = fakeredis.FakeServer()
        pool = [Worker(f"worker-{i}", server, lease_ms=45_000) for i in range(3)]
        ticker = _ticker()
        await _seed_holding(session_factory, ticker)
        clock = FakeClock()
        fetcher = CountingFetcher(clock, ticker)
        sink = SpySink(MarketPriceSync(session_factory))
        try:
            for _ in range(6):
                outcomes = await asyncio.gather(*(w.tick(fetcher, sink) for w in pool))
                assert outcomes.count(TickOutcome.LEADER) == 1
                for worker in pool:
                    await worker.follow()
                assert len({w.l1.generated_at for w in pool if w.l1 is not None}) == 1
                clock.advance()
            assert len(fetcher.downloads) == 2
            _assert_single_writer_per_snapshot(sink.records)
        finally:
            for worker in pool:
                await worker.client.aclose()


# ---------------------------------------------------------------------------
# Lifespan wiring
# ---------------------------------------------------------------------------


async def test_lifespan_wires_the_shared_store_and_releases_the_lease(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import main as main_module

    server = fakeredis.FakeServer()
    started: dict[str, Any] = {}

    async def no_op_init_db() -> None:
        return None

    def fake_start(on_real_prices: Any = None, **_kwargs: Any) -> None:
        started["store"] = Provider._STATE_STORE
        started["coordinator"] = Provider._COORDINATOR

    async def fake_stop() -> None:
        return None

    monkeypatch.setattr(main_module, "init_db", no_op_init_db)
    monkeypatch.setattr(main_module, "_market_prewarm_enabled", lambda: True)
    monkeypatch.setattr(main_module.settings, "MARKET_STATE_BACKEND", "redis")
    monkeypatch.setattr(
        redis_market_state,
        "build_redis_client",
        lambda _url: fakeredis.FakeAsyncRedis(server=server),
    )
    monkeypatch.setattr(Provider, "start_background_sync", fake_start)
    monkeypatch.setattr(Provider, "stop_background_sync", fake_stop)

    async with main_module.lifespan(main_module.app):
        coordinator = started["coordinator"]
        assert isinstance(started["store"], RedisMarketStateStore)
        assert await coordinator.try_lead() is True

    raw = fakeredis.FakeRedis(server=server)
    assert raw.get(LOCK_KEY) is None, "shutdown releases the own lease"
    assert Provider._STATE_STORE is None
    assert Provider._COORDINATOR is None


# ---------------------------------------------------------------------------
# Real Redis + PostgreSQL, two processes
# ---------------------------------------------------------------------------


TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL") or ""


def _guard_test_redis_url(url: str) -> None:
    """Like the ``_test`` database guard: never run against database 0 of a shared Redis."""
    database = make_url(url.replace("redis://", "postgresql://", 1)).database or "0"
    if database in ("", "0"):
        pytest.fail("TEST_REDIS_URL must select a non-zero Redis database, e.g. /15")


def _read_events(*paths: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for path in paths:
        if path.exists():
            events.extend(json.loads(line) for line in path.read_text().splitlines() if line)
    return sorted(events, key=lambda e: e["t"])


def _spawn(name: str, ticker: str, results: Path, duration: float) -> subprocess.Popen[bytes]:
    assert TEST_DATABASE_URL is not None
    return subprocess.Popen(  # noqa: S603 - fixed interpreter and module, test-only arguments
        [
            sys.executable,
            "-m",
            "tests.integration.multiworker_market_sync_worker",
            "--name",
            name,
            "--redis-url",
            TEST_REDIS_URL,
            "--db-url",
            TEST_DATABASE_URL,
            "--ticker",
            ticker,
            "--results",
            str(results),
            "--duration",
            str(duration),
        ],
        cwd=BACKEND_DIR,
        env={**os.environ, "PYTHONPATH": str(BACKEND_DIR)},
    )


async def _wait_for_lock_owner(client: Redis, owner: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await client.get(LOCK_KEY) == owner.encode():
            return
        await asyncio.sleep(0.1)
    pytest.fail(f"{owner} never took the lease")


async def _cleanup(factory: async_sessionmaker[AsyncSession], seeded: Seeded) -> None:
    async with factory() as session:
        await session.execute(delete(HoldingModel).where(HoldingModel.id == seeded.holding_id))
        await session.execute(
            delete(PortfolioModel).where(PortfolioModel.id == seeded.portfolio_id)
        )
        await session.execute(delete(UserModel).where(UserModel.id == seeded.user_id))
        await session.execute(delete(AssetModel).where(AssetModel.ticker == seeded.ticker))
        await session.commit()


@pytest.mark.redis_real
@pytest.mark.postgres_only
async def test_two_processes_share_prices_without_duplicate_writes(
    migrated_test_database: str | None, tmp_path: Path
) -> None:
    assert migrated_test_database is not None
    _guard_test_redis_url(TEST_REDIS_URL)
    redis_client = Redis.from_url(TEST_REDIS_URL)
    engine = create_async_engine(migrated_test_database, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ticker = _ticker()
    shared_keys = (LOCK_KEY, SNAPSHOT_KEY, REFRESH_KEY, DOWNLOAD_COUNTER_KEY)
    await redis_client.delete(*shared_keys)
    seeded = await _seed_holding(factory, ticker)
    results_a, results_b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    try:
        # A leads first and then "hangs" (exits without releasing); B must take over.
        proc_a = _spawn("proc-a", ticker, results_a, duration=6.0)
        await _wait_for_lock_owner(redis_client, "proc-a")
        proc_b = _spawn("proc-b", ticker, results_b, duration=10.0)
        for proc in (proc_a, proc_b):
            assert await asyncio.to_thread(proc.wait, 60) == 0

        events = _read_events(results_a, results_b)
        downloads = [e for e in events if e["event"] == "download"]
        persists = [e for e in events if e["event"] == "persist"]
        ticks = [e for e in events if e["event"] == "tick"]

        # One download per 0.6 s window, across both processes and the handover.
        gaps = [b["t"] - a["t"] for a, b in zip(downloads, downloads[1:], strict=False)]
        assert downloads and all(gap >= 0.5 for gap in gaps), gaps
        assert {e["worker"] for e in downloads} == {"proc-a", "proc-b"}
        assert [e["n"] for e in downloads] == list(range(1, len(downloads) + 1))

        # Each snapshot is persisted by one process at most, with rows > 0 at most once.
        writers: dict[str, set[str]] = defaultdict(set)
        for e in persists:
            writers[e["generated_at"]].add(e["worker"])
        assert all(len(names) == 1 for names in writers.values()), writers
        writes = [e for e in persists if e["rows"] > 0]
        assert len({e["generated_at"] for e in writes}) == len(writes)
        assert len(writes) == len(downloads)

        # Consistent reads: every cycle seen by both processes carries the same price.
        seen: dict[str, dict[str, float]] = defaultdict(dict)
        for e in ticks:
            if e["generated_at"] is not None:
                seen[e["generated_at"]][e["worker"]] = e["price"]
        shared_cycles = [prices for prices in seen.values() if len(prices) == 2]
        assert shared_cycles, "both processes must have read at least one common cycle"
        assert all(len(set(prices.values())) == 1 for prices in shared_cycles)

        final = redis_market_state.codec.decode_snapshot(await redis_client.get(SNAPSHOT_KEY))
        assert final is not None
        expected = Decimal(str(final.real_prices[ticker]["price"]))
        assert await _holding_price(factory, seeded.holding_id) == expected
        assert expected == Decimal(str(downloads[-1]["price"]))
    finally:
        await _cleanup(factory, seeded)
        await redis_client.delete(*shared_keys)
        await redis_client.aclose()
        await engine.dispose()
