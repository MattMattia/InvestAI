"""
Integration tests for real OHLCV bar persistence (L-09, T-2.1.4 / §2.3, Criteria 4 & 7).

Covers MarketBarSync.persist_bars across SQLite and PostgreSQL/TimescaleDB:
- Idempotent INSERT ... ON CONFLICT (ticker, timeframe, timestamp) DO NOTHING
- Closed-bar boundaries (5m: ts + 35m <= now; 1d: now >= official close + 30m, incl. 2026-12-24 15:00)
- 1d timestamp normalization to official session open (10:30 ART) and session_type CORE
- 5m exact-5-minute-multiple filtering and MultiCalendarSessionManager session_type (never MAINTENANCE)
- Defense-in-depth validation: YAHOO_LIVE only, tz-aware, finite/positive/coherent OHLC, non-negative volume,
  null-filled exclusion, US USD exclusion, Decimal-from-str conversion, single invalid bar discarded alone
- Parameter-limit safe batching in SQLite and PostgreSQL
- Lifespan wiring in app.main
- Concurrent PostgreSQL leaders writing identical bars
- Insertion into a compressed TimescaleDB hypertable chunk
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from app.domain.ports.market_state_store import RealBarInput
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.domain.services.session_manager import (
    MarketCalendarId,
    MultiCalendarSessionManager,
    SessionInfo,
    SessionState,
)
from app.infrastructure.db.models.market_data import MarketBarModel
from app.services.market_bar_sync import MarketBarSync
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

ART_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


def _bar(
    *,
    ticker: str = "GGAL",
    timeframe: str = "5m",
    timestamp: datetime | str = datetime(2026, 12, 22, 14, 0, tzinfo=UTC),
    open: Any = "5000.25",
    high: Any = "5050.50",
    low: Any = "4980.10",
    close: Any = "5025.75",
    volume: Any = "12500",
    data_source: str = "YAHOO_LIVE",
    vwap: Any = None,
    session_type: str | None = None,
    currency: str | None = None,
    market: str | None = None,
    asset_type: str | None = None,
    yahoo_symbol: str | None = None,
    has_filled_values: bool = False,
) -> RealBarInput:
    return RealBarInput(
        ticker=ticker,
        timeframe=timeframe,
        timestamp=timestamp,
        open=open,
        high=high,
        low=low,
        close=close,
        volume=volume,
        data_source=data_source,
        vwap=vwap,
        session_type=session_type,
        currency=currency,
        market=market,
        asset_type=asset_type,
        yahoo_symbol=yahoo_symbol,
        has_filled_values=has_filled_values,
    )


async def _fetch_bars(
    session_factory: async_sessionmaker[AsyncSession],
    ticker: str,
    timeframe: str | None = None,
) -> list[MarketBarModel]:
    async with session_factory() as session:
        stmt = select(MarketBarModel).where(MarketBarModel.ticker == ticker)
        if timeframe is not None:
            stmt = stmt.where(MarketBarModel.timeframe == timeframe)
        stmt = stmt.order_by(MarketBarModel.timestamp)
        return list((await session.execute(stmt)).scalars().all())


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def test_persist_bars_idempotent_on_duplicate_10_closed_bars(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Criterion 4: persisting the same 10 closed bars twice leaves exactly 10 rows."""
    base_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)  # 11:00 ART (BYMA CORE)
    now = base_ts + timedelta(hours=2)
    bars = [
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=5 * i),
            open=f"{5000 + i}.10",
            high=f"{5020 + i}.50",
            low=f"{4990 + i}.00",
            close=f"{5010 + i}.25",
            volume=f"{1000 + i * 10}",
        )
        for i in range(10)
    ]
    sync = MarketBarSync(session_factory, clock=lambda: now)

    first = await sync.persist_bars(bars)
    second = await sync.persist_bars(bars)

    assert first == 10
    assert second == 0
    rows = await _fetch_bars(session_factory, "GGAL", "5m")
    assert len(rows) == 10
    assert all(r.session_type == "CORE" for r in rows)


async def test_5m_bar_boundary_34min_writes_0_and_35min_writes_1(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Criterion 4: 5m bar with now = ts + 34m writes 0 rows; now = ts + 35m writes 1 row."""
    bar_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)  # 11:00 ART
    clock = {"now": bar_ts + timedelta(minutes=34)}
    sync = MarketBarSync(session_factory, clock=lambda: clock["now"])
    bar = _bar(ticker="YPFD", timeframe="5m", timestamp=bar_ts)

    assert await sync.persist_bars([bar]) == 0
    assert await _fetch_bars(session_factory, "YPFD", "5m") == []

    clock["now"] = bar_ts + timedelta(minutes=35)
    assert await sync.persist_bars([bar]) == 1
    rows = await _fetch_bars(session_factory, "YPFD", "5m")
    assert len(rows) == 1
    assert _as_utc(rows[0].timestamp) == bar_ts
    assert rows[0].session_type == "CORE"


async def test_1d_bar_boundary_regular_day_early_close_2026_12_24_and_fixed_income(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1d closure uses calendar official close + 30m, including 2026-12-24 15:00 ART early close."""
    clock = {"now": datetime(2026, 12, 22, 18, 29, tzinfo=ART_TZ).astimezone(UTC)}
    sync = MarketBarSync(session_factory, clock=lambda: clock["now"])

    # 1. Regular BYMA equity day (2026-12-22 closes 18:00 ART -> closed at 18:30 ART)
    reg_bar = _bar(
        ticker="GGAL",
        timeframe="1d",
        timestamp=datetime(2026, 12, 22, 16, 45, tzinfo=ART_TZ),
    )
    assert await sync.persist_bars([reg_bar]) == 0
    clock["now"] = datetime(2026, 12, 22, 18, 30, tzinfo=ART_TZ).astimezone(UTC)
    assert await sync.persist_bars([reg_bar]) == 1
    reg_rows = await _fetch_bars(session_factory, "GGAL", "1d")
    assert len(reg_rows) == 1
    assert _as_utc(reg_rows[0].timestamp) == datetime(
        2026, 12, 22, 10, 30, tzinfo=ART_TZ
    ).astimezone(UTC)
    assert reg_rows[0].session_type == "CORE"

    # 2. Early-close BYMA equity day (2026-12-24 closes 15:00 ART -> closed at 15:30 ART)
    early_bar = _bar(
        ticker="PAMP",
        timeframe="1d",
        timestamp=datetime(2026, 12, 24, 14, 59, tzinfo=ART_TZ),
    )
    clock["now"] = datetime(2026, 12, 24, 15, 29, tzinfo=ART_TZ).astimezone(UTC)
    assert await sync.persist_bars([early_bar]) == 0
    clock["now"] = datetime(2026, 12, 24, 15, 30, tzinfo=ART_TZ).astimezone(UTC)
    assert await sync.persist_bars([early_bar]) == 1
    early_rows = await _fetch_bars(session_factory, "PAMP", "1d")
    assert len(early_rows) == 1
    assert _as_utc(early_rows[0].timestamp) == datetime(
        2026, 12, 24, 10, 30, tzinfo=ART_TZ
    ).astimezone(UTC)
    assert early_rows[0].session_type == "CORE"

    # 3. BYMA fixed income (AL30 closes 17:00 ART -> closed at 17:30 ART)
    bond_bar = _bar(
        ticker="AL30",
        timeframe="1d",
        timestamp=datetime(2026, 12, 22, 16, 10, tzinfo=ART_TZ),
    )
    clock["now"] = datetime(2026, 12, 22, 17, 29, tzinfo=ART_TZ).astimezone(UTC)
    assert await sync.persist_bars([bond_bar]) == 0
    clock["now"] = datetime(2026, 12, 22, 17, 30, tzinfo=ART_TZ).astimezone(UTC)
    assert await sync.persist_bars([bond_bar]) == 1
    bond_rows = await _fetch_bars(session_factory, "AL30", "1d")
    assert len(bond_rows) == 1
    assert _as_utc(bond_rows[0].timestamp) == datetime(
        2026, 12, 22, 10, 30, tzinfo=ART_TZ
    ).astimezone(UTC)
    assert bond_rows[0].session_type == "CORE"


async def test_1d_bar_dated_on_a_day_without_byma_session_is_never_stored(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A holiday or weekend has no official close, so Yahoo's filler bar is not a session."""
    now = datetime(2026, 12, 29, 21, 40, tzinfo=UTC)
    sync = MarketBarSync(session_factory, clock=lambda: now)
    holiday = _bar(timeframe="1d", timestamp=datetime(2026, 12, 25, 14, 0, tzinfo=UTC))
    saturday = _bar(timeframe="1d", timestamp=datetime(2026, 12, 26, 14, 0, tzinfo=UTC))
    trading_day = _bar(timeframe="1d", timestamp=datetime(2026, 12, 28, 14, 0, tzinfo=UTC))

    assert await sync.persist_bars([holiday, saturday, trading_day]) == 1

    stored = await _fetch_bars(session_factory, "GGAL", "1d")
    assert [_as_utc(b.timestamp) for b in stored] == [datetime(2026, 12, 28, 13, 30, tzinfo=UTC)]


async def test_1d_two_downloads_same_day_different_hours_leave_single_row(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two downloads of the same trading day with different timestamps normalize to 10:30 ART (1 row)."""
    now = datetime(2026, 12, 22, 19, 0, tzinfo=ART_TZ).astimezone(UTC)
    sync = MarketBarSync(session_factory, clock=lambda: now)

    first_download = _bar(
        ticker="AAPL",
        timeframe="1d",
        timestamp=datetime(2026, 12, 22, 17, 59, 12, tzinfo=ART_TZ),
        close="15120.50",
        high="15200.00",
        low="15000.00",
        open="15050.00",
    )
    second_download = _bar(
        ticker="AAPL",
        timeframe="1d",
        timestamp=datetime(2026, 12, 22, 10, 30, 0, tzinfo=ART_TZ),
        close="15125.00",
        high="15200.00",
        low="15000.00",
        open="15050.00",
    )

    assert await sync.persist_bars([first_download]) == 1
    assert await sync.persist_bars([second_download]) == 0
    rows = await _fetch_bars(session_factory, "AAPL", "1d")
    assert len(rows) == 1
    expected_ts = datetime(2026, 12, 22, 10, 30, tzinfo=ART_TZ).astimezone(UTC)
    assert _as_utc(rows[0].timestamp) == expected_ts
    assert rows[0].session_type == "CORE"
    assert rows[0].close_price == Decimal("15120.50000000")


async def test_5m_discards_non_multiple_timestamps_and_sets_session_type_never_maintenance(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """5m discards non-multiples of 5 min, derives session_type from session manager, rejects MAINTENANCE."""
    now = datetime(2026, 12, 23, 0, 0, tzinfo=UTC)
    sync = MarketBarSync(session_factory, clock=lambda: now)

    bars = [
        # Non-multiples of 5m -> rejected
        _bar(ticker="GGAL", timeframe="5m", timestamp=datetime(2026, 12, 22, 14, 2, tzinfo=UTC)),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=datetime(2026, 12, 22, 14, 5, 15, tzinfo=UTC),
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=datetime(2026, 12, 22, 14, 10, 0, 500, tzinfo=UTC),
        ),
        # Valid 5m in BYMA CORE (11:05 ART = 14:05 UTC)
        _bar(ticker="GGAL", timeframe="5m", timestamp=datetime(2026, 12, 22, 14, 5, tzinfo=UTC)),
        # Valid 5m in BYMA CLOSED (18:05 ART = 21:05 UTC)
        _bar(ticker="GGAL", timeframe="5m", timestamp=datetime(2026, 12, 22, 21, 5, tzinfo=UTC)),
        # Explicit MAINTENANCE session_type -> rejected
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=datetime(2026, 12, 22, 14, 15, tzinfo=UTC),
            session_type="MAINTENANCE",
        ),
    ]

    inserted = await sync.persist_bars(bars)
    assert inserted == 2
    rows = await _fetch_bars(session_factory, "GGAL", "5m")
    assert len(rows) == 2
    assert [r.session_type for r in rows] == ["CORE", "CLOSED"]

    # Also verify a session manager reporting MAINTENANCE discards the bar
    class _MaintenanceSessionManager(MultiCalendarSessionManager):
        def get_session(
            self, calendar: MarketCalendarId, at: datetime | None = None
        ) -> SessionInfo:
            info = super().get_session(calendar, at=at)
            return SessionInfo(
                calendar=info.calendar,
                state=SessionState.MAINTENANCE,
                is_trading_active=False,
                expects_new_prices=False,
                next_transition_at=info.next_transition_at,
                next_state=info.next_state,
                session_open_local=info.session_open_local,
                session_close_local=info.session_close_local,
                calendar_data_complete=info.calendar_data_complete,
            )

    maint_sync = MarketBarSync(
        session_factory,
        clock=lambda: now,
        session_manager=_MaintenanceSessionManager(clock=lambda: now),
    )
    assert (
        await maint_sync.persist_bars(
            [
                _bar(
                    ticker="GGAL",
                    timeframe="5m",
                    timestamp=datetime(2026, 12, 22, 14, 20, tzinfo=UTC),
                )
            ]
        )
        == 0
    )


async def test_invalid_bars_discarded_individually_without_losing_valid_bars(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Final defense-in-depth filter rejects every malformed/US/filled bar alone and keeps valid ones."""
    base_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
    now = base_ts + timedelta(hours=3)
    sync = MarketBarSync(session_factory, clock=lambda: now)

    bars = [
        # Wrong data_source
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts,
            data_source="CACHE_FALLBACK",
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=5),
            data_source="YAHOO_US_LIVE",
        ),
        # Marked as having null-filled values (e.g. volume=10000 synthetic fill)
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=10),
            volume=10000,
            has_filled_values=True,
        ),
        # Naive timestamp (no timezone)
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=datetime(2026, 12, 22, 14, 15),  # noqa: DTZ001
        ),
        # Non-finite / non-positive / boolean OHLC
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=20),
            open=float("nan"),
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=25),
            high=float("inf"),
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=30),
            low=0,
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=35),
            close=-5.0,
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=40),
            open=True,
        ),
        # Incoherent OHLC (high < close, low > open)
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=45),
            open="100",
            high="101",
            low="99",
            close="105",
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=50),
            open="100",
            high="105",
            low="102",
            close="103",
        ),
        # Negative or non-finite volume
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=55),
            volume=-1,
        ),
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=60),
            volume=float("nan"),
        ),
        # US USD bars must never be stored
        _bar(
            ticker="AAPL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=65),
            currency="USD",
        ),
        _bar(
            ticker="NVDA",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=70),
            market="NASDAQ",
            currency="USD",
        ),
        _bar(
            ticker="AAPL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=75),
            yahoo_symbol="AAPL",
        ),
        # VALID #1: volume == 0 reported by Yahoo is NOT null and must be persisted
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=80),
            open=0.1,
            high=0.3,
            low=0.1,
            close=0.2,
            volume=0,
        ),
        # VALID #2: 8-decimal precision from str/float without Decimal(float) binary noise
        _bar(
            ticker="GGAL",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=85),
            open=15120.12345678,
            high="15125.87654321",
            low="15110.00000001",
            close=15122.1,
            volume=500,
        ),
    ]

    inserted = await sync.persist_bars(bars)
    assert inserted == 2

    rows = await _fetch_bars(session_factory, "GGAL", "5m")
    assert len(rows) == 2

    assert rows[0].volume == Decimal("0.0000")
    assert rows[0].open_price == Decimal("0.10000000")
    assert rows[0].close_price == Decimal("0.20000000")

    assert rows[1].open_price == Decimal("15120.12345678")
    assert rows[1].high_price == Decimal("15125.87654321")
    assert rows[1].low_price == Decimal("15110.00000001")
    assert rows[1].close_price == Decimal("15122.10000000")
    assert rows[1].volume == Decimal("500.0000")

    # Ensure zero US bars landed under AAPL or NVDA
    assert await _fetch_bars(session_factory, "AAPL", "5m") == []
    assert await _fetch_bars(session_factory, "NVDA", "5m") == []


async def test_persist_bars_batches_large_input_within_dialect_parameter_limit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """250 bars (2,500 params > SQLite 999 limit) persist cleanly in parameter-safe chunks."""
    base_ts = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    now = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    bars = [
        _bar(
            ticker="MELI",
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=5 * i),
            open="27800.00",
            high="27900.00",
            low="27700.00",
            close="27850.00",
            volume=100 + i,
        )
        for i in range(250)
    ]
    sync = MarketBarSync(session_factory, clock=lambda: now)

    inserted = await sync.persist_bars(bars)
    assert inserted == 250
    assert await sync.persist_bars(bars) == 0

    async with session_factory() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(MarketBarModel)
                .where(MarketBarModel.ticker == "MELI", MarketBarModel.timeframe == "5m")
            )
        ).scalar_one()
    assert count == 250


async def test_lifespan_wires_background_sync_to_bar_persistence(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """app.main lifespan injects MarketBarSync.persist_bars alongside MarketPriceSync.persist."""
    from app import main as main_module

    received: dict[str, Any] = {}

    async def no_op_init_db() -> None:
        return None

    def fake_start(
        on_real_prices: Any = None,
        on_connector_attempt: Any = None,
        on_real_bars: Any = None,
    ) -> None:
        received["prices_sink"] = on_real_prices
        received["bars_sink"] = on_real_bars

    async def fake_stop() -> None:
        received["stopped"] = True

    monkeypatch.setattr(main_module, "init_db", no_op_init_db)
    monkeypatch.setattr(main_module, "_market_prewarm_enabled", lambda: True)
    monkeypatch.setattr(Provider, "start_background_sync", fake_start)
    monkeypatch.setattr(Provider, "stop_background_sync", fake_stop)

    async with main_module.lifespan(main_module.app):
        pass

    bars_sink = received["bars_sink"]
    assert isinstance(getattr(bars_sink, "__self__", None), MarketBarSync)
    assert bars_sink.__func__ is MarketBarSync.persist_bars
    assert received["stopped"] is True


async def test_end_to_end_leader_tick_persists_closed_raw_yahoo_bars_to_db(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full leader tick: Yahoo -> _get_real_bars -> _run_coordinated_tick -> MarketBarSync -> DB."""
    import fakeredis
    from app.domain.services import market_data_provider as mdp
    from app.infrastructure.cache.market_sync_coordinator import MarketSyncCoordinator
    from app.infrastructure.cache.redis_market_state import RedisMarketStateStore
    from app.infrastructure.market_data import ssrf_guard

    t1 = datetime(2026, 12, 22, 16, 30, tzinfo=UTC)  # 13:30 ART -> closed at 17:05 UTC (vol=0)
    t2 = datetime(2026, 12, 22, 16, 35, tzinfo=UTC)  # 13:35 ART -> null volume (must NOT persist)
    t3 = datetime(
        2026, 12, 22, 16, 40, tzinfo=UTC
    )  # 13:40 ART -> unclosed at 17:14, closed at 17:15
    clock = {"now": datetime(2026, 12, 22, 17, 14, tzinfo=UTC)}

    payload_5m = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketOpen": 5999.0, "currency": "ARS"},
                    "timestamp": [int(t1.timestamp()), int(t2.timestamp()), int(t3.timestamp())],
                    "indicators": {
                        "quote": [
                            {
                                "open": [5000.1234, 5010.0, 5020.0],
                                "high": [5015.0, 5025.0, 5035.0],
                                "low": [4995.0, 5005.0, 5015.0],
                                "close": [5010.0, 5020.0, 5030.0],
                                "volume": [0, None, 250],
                            }
                        ]
                    },
                }
            ]
        }
    }

    class _FakeResp:
        def __init__(self, status_code: int, body: Any) -> None:
            self.status_code = status_code
            self._body = body

        def json(self) -> Any:
            return self._body

    class _FakeClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_e: Any) -> None:
            return None

        async def get(self, url: str, **_k: Any) -> _FakeResp:
            if "interval=5m" in url and "GGAL.BA" in url:
                return _FakeResp(200, payload_5m)
            return _FakeResp(404, {})

    universe = [
        {
            "ticker": "GGAL",
            "name": "Galicia",
            "asset_type": "STOCK",
            "currency": "ARS",
            "yahoo_symbol": "GGAL.BA",
            "target_price": 5000.0,
        }
    ]
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    store = RedisMarketStateStore(client)
    monkeypatch.setattr(mdp.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", lambda u, **_k: u)
    monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_CATALOG", universe)
    monkeypatch.setattr(mdp, "BYMA_CURATED_UNIVERSE_MAP", {"GGAL": dict(universe[0])})
    monkeypatch.setattr(Provider, "PREWARM_TICKERS", ("GGAL",))
    monkeypatch.setattr(Provider, "PREWARM_TIMEFRAMES", ("1D",))
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(
        Provider,
        "_REAL_PRICES",
        {
            "GGAL": {
                "price": 5888.0,
                "previous_close": 4950.0,
                "source": "YAHOO_LIVE",
                "observed_at": clock["now"].isoformat(),
            }
        },
    )
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_PENDING_PERSIST_BARS", [])
    monkeypatch.setattr(Provider, "_LAST_PERSISTED_BAR_TS", {})
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: clock["now"]))
    monkeypatch.setattr(Provider, "_STATE_STORE", store)

    bar_sync = MarketBarSync(session_factory, clock=lambda: clock["now"])
    coordinator = MarketSyncCoordinator(store, token="leader-e2e")
    try:
        # Tick 1 at 17:14 UTC: t1 persists with original Yahoo open (5000.1234, NOT 5999) and vol=0;
        # t2 skipped (null volume); t3 skipped (unclosed) and watermark stays at t1.
        await Provider._run_coordinated_tick(
            coordinator,
            on_real_prices=None,
            on_connector_attempt=None,
            on_real_bars=bar_sync.persist_bars,
        )
        rows_after_t1 = await _fetch_bars(session_factory, "GGAL", "5m")
        assert len(rows_after_t1) == 1
        assert _as_utc(rows_after_t1[0].timestamp) == t1
        assert rows_after_t1[0].open_price == Decimal("5000.12340000")
        assert rows_after_t1[0].close_price == Decimal("5010.00000000")
        assert rows_after_t1[0].volume == Decimal("0.0000")
        assert Provider._LAST_PERSISTED_BAR_TS[("GGAL", "5m")] == t1

        # Tick 2 at 17:15 UTC (cache cleared): t3 is now closed and persists with original close (5030, NOT 5888)
        clock["now"] = datetime(2026, 12, 22, 17, 15, tzinfo=UTC)
        Provider._BARS_CACHE.clear()
        await client.flushdb()
        await Provider._run_coordinated_tick(
            coordinator,
            on_real_prices=None,
            on_connector_attempt=None,
            on_real_bars=bar_sync.persist_bars,
        )
        rows_after_t2 = await _fetch_bars(session_factory, "GGAL", "5m")
        assert len(rows_after_t2) == 2
        assert _as_utc(rows_after_t2[1].timestamp) == t3
        assert rows_after_t2[1].close_price == Decimal("5030.00000000")
        assert rows_after_t2[1].volume == Decimal("250.0000")
        assert Provider._LAST_PERSISTED_BAR_TS[("GGAL", "5m")] == t3
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# PostgreSQL-only concurrency & TimescaleDB compressed chunk tests
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_postgres_concurrent_leaders_persist_same_bars_without_errors_or_duplicates(
    test_engine: AsyncEngine,
) -> None:
    """Two leaders writing identical bars concurrently on PostgreSQL leave 1 copy and no errors."""
    committed_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        autoflush=False,
        expire_on_commit=False,
    )
    ticker = f"C{uuid.uuid4().hex[:8].upper()}"
    base_ts = datetime(2026, 12, 22, 14, 0, tzinfo=UTC)
    now = base_ts + timedelta(hours=3)
    bars = [
        _bar(
            ticker=ticker,
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=5 * i),
            open="5000.00",
            high="5050.00",
            low="4950.00",
            close="5025.00",
            volume=1000 + i,
        )
        for i in range(20)
    ]

    leader_a = MarketBarSync(committed_factory, clock=lambda: now)
    leader_b = MarketBarSync(committed_factory, clock=lambda: now)

    try:
        inserted_a, inserted_b = await asyncio.gather(
            leader_a.persist_bars(bars),
            leader_b.persist_bars(bars),
        )
        assert inserted_a + inserted_b == 20

        async with committed_factory() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(MarketBarModel)
                    .where(MarketBarModel.ticker == ticker, MarketBarModel.timeframe == "5m")
                )
            ).scalar_one()
        assert count == 20
    finally:
        async with committed_factory() as session:
            await session.execute(sa.delete(MarketBarModel).where(MarketBarModel.ticker == ticker))
            await session.commit()


@pytest.mark.postgres_only
async def test_timescaledb_insert_on_conflict_into_compressed_chunk(
    test_engine: AsyncEngine,
) -> None:
    """INSERT ... ON CONFLICT DO NOTHING works cleanly on a compressed TimescaleDB chunk."""
    committed_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        autoflush=False,
        expire_on_commit=False,
    )
    async with committed_factory() as session:
        has_ts = bool(
            (
                await session.execute(
                    sa.text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
                )
            ).scalar_one_or_none()
        )
    if not has_ts:
        if os.environ.get("CI"):
            pytest.fail("TimescaleDB extension must be installed in CI")
        pytest.skip("TimescaleDB extension is not installed on this PostgreSQL server")

    # Isolated historical chunk window (Jan 2020) so compression and cleanup stay self-contained
    ticker = f"TS{uuid.uuid4().hex[:8].upper()}"
    base_ts = datetime(2020, 1, 6, 14, 0, tzinfo=UTC)
    now = datetime(2026, 12, 22, 20, 0, tzinfo=UTC)
    sync = MarketBarSync(committed_factory, clock=lambda: now)

    initial_bars = [
        _bar(
            ticker=ticker,
            timeframe="5m",
            timestamp=base_ts + timedelta(minutes=5 * i),
            open="4900.00",
            high="4950.00",
            low="4880.00",
            close="4920.00",
            volume=2000 + i,
        )
        for i in range(5)
    ]

    try:
        assert await sync.persist_bars(initial_bars) == 5

        async with committed_factory() as session:
            chunks = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT show_chunks("
                            "  'market_bars',"
                            "  older_than => TIMESTAMPTZ '2020-02-01T00:00:00Z',"
                            "  newer_than => TIMESTAMPTZ '2020-01-01T00:00:00Z'"
                            ")::text AS chunk_name"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(chunks) >= 1
            for chunk_name in chunks:
                await session.execute(
                    sa.text("SELECT compress_chunk(CAST(:chunk AS regclass))"),
                    {"chunk": chunk_name},
                )
            await session.commit()

            compressed_count = (
                await session.execute(
                    sa.text(
                        "SELECT count(*) FROM timescaledb_information.chunks "
                        "WHERE hypertable_name = 'market_bars' "
                        "  AND range_start >= TIMESTAMPTZ '2020-01-01T00:00:00Z' "
                        "  AND range_end <= TIMESTAMPTZ '2020-02-01T00:00:00Z' "
                        "  AND is_compressed = TRUE"
                    )
                )
            ).scalar_one()
            assert compressed_count >= 1

        # Mix 3 duplicates + 2 new bars inside the SAME compressed chunk
        followup_bars = initial_bars[:3] + [
            _bar(
                ticker=ticker,
                timeframe="5m",
                timestamp=base_ts + timedelta(minutes=5 * i),
                open="4920.00",
                high="4960.00",
                low="4910.00",
                close="4940.00",
                volume=3000 + i,
            )
            for i in (5, 6)
        ]
        inserted = await sync.persist_bars(followup_bars)
        assert inserted == 2

        async with committed_factory() as session:
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(MarketBarModel)
                    .where(
                        MarketBarModel.ticker == ticker,
                        MarketBarModel.timeframe == "5m",
                    )
                )
            ).scalar_one()
        assert total == 7
    finally:
        async with committed_factory() as session:
            await session.execute(
                sa.text(
                    "SELECT drop_chunks("
                    "  'market_bars',"
                    "  older_than => TIMESTAMPTZ '2020-02-01T00:00:00Z',"
                    "  newer_than => TIMESTAMPTZ '2020-01-01T00:00:00Z'"
                    ")"
                )
            )
            await session.commit()
