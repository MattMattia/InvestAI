"""
One simulated uvicorn worker for the ``redis_real`` multi-worker test (L-05, T-1.2.5).

Run as ``python -m tests.integration.multiworker_market_sync_worker --name ... --results ...``.
It ticks a real ``MarketSyncCoordinator`` against a real Redis and persists through a real
``MarketPriceSync`` on PostgreSQL. The fake fetcher downloads at most once per shared window
and every event is appended as a JSON line to ``--results`` for the parent test to check.

Not a test module: the file name does not start with ``test_``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.domain.ports.market_state_store import MarketSnapshot
from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator
from app.infrastructure.cache.redis_market_state import RedisMarketStateStore, build_redis_client
from app.services.market_price_sync import MarketPriceSync
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

DOWNLOAD_COUNTER_KEY = "investai:test:multiworker:downloads"


def snapshot_for(ticker: str, price: float, last_sync: datetime) -> MarketSnapshot:
    now = datetime.now(UTC)
    return MarketSnapshot(
        generated_at=now,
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


class Recorder:
    def __init__(self, path: Path, name: str) -> None:
        self._path = path
        self._name = name

    def __call__(self, event: str, **fields: Any) -> None:
        line = json.dumps({"event": event, "worker": self._name, "t": time.time(), **fields})
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


async def run(args: argparse.Namespace) -> None:
    record = Recorder(Path(args.results), args.name)
    client = build_redis_client(args.redis_url)
    store = RedisMarketStateStore(client, lease_ms=args.lease_ms)
    coordinator = MarketSyncCoordinator(store, token=args.name)
    engine = create_async_engine(args.db_url, poolclass=NullPool)
    price_sync = MarketPriceSync(async_sessionmaker(engine, expire_on_commit=False))
    local: dict[str, MarketSnapshot | None] = {"l1": None}

    async def on_follow() -> None:
        snapshot = await store.load_snapshot()
        if snapshot is not None:
            local["l1"] = snapshot

    async def fetch() -> MarketSnapshot:
        l1 = local["l1"]
        now = datetime.now(UTC)
        last_sync = l1.last_external_sync_at if l1 is not None else None
        if last_sync is None or (now - last_sync).total_seconds() >= args.window:
            downloads = await client.incr(DOWNLOAD_COUNTER_KEY)
            price = 100.0 + downloads
            record("download", n=downloads, price=price)
            snapshot = snapshot_for(args.ticker, price, now)
        else:
            price = float(l1.real_prices[args.ticker]["price"])
            snapshot = snapshot_for(args.ticker, price, last_sync)
        local["l1"] = snapshot
        return snapshot

    async def sink(prices: dict[str, dict[str, Any]]) -> int:
        rows = await price_sync.persist(prices)
        record(
            "persist",
            generated_at=local["l1"].generated_at.isoformat() if local["l1"] else None,
            rows=rows,
            price=prices[args.ticker]["price"],
        )
        return rows

    deadline = time.monotonic() + args.duration
    try:
        while time.monotonic() < deadline:
            outcome = await coordinator.run_tick(fetch=fetch, sink=sink, on_follow=on_follow)
            view = local["l1"]
            record(
                "tick",
                outcome=outcome.value,
                generated_at=view.generated_at.isoformat() if view else None,
                price=float(view.real_prices[args.ticker]["price"]) if view else None,
            )
            await asyncio.sleep(args.tick)
    finally:
        # A crashed or hung worker never releases: the lease must expire on its own.
        if args.release:
            await coordinator.release()
        await client.aclose()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--redis-url", required=True)
    parser.add_argument("--db-url", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--results", required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--tick", type=float, default=0.2)
    parser.add_argument("--window", type=float, default=0.6)
    parser.add_argument("--lease-ms", type=int, default=1_000)
    parser.add_argument("--release", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
