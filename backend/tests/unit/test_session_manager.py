"""
Unit and property-based tests for MultiCalendarSessionManager (L-08, T-2.1.2).

Covers all verification timestamps, DST transitions, calendar resolution precedence,
Layer 1 import purity, delegation compatibility, and Hypothesis invariants from
docs/designs/L-08/01-calendario-sesiones.md.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import warnings
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from app.domain.services.market_calendars_data import (
    BYMA_COMPLETE_YEARS,
    US_COMPLETE_YEARS,
)
from app.domain.services.session_manager import (
    CalendarResolution,
    MarketCalendarId,
    MultiCalendarSessionManager,
    SessionConfig,
    SessionInfo,
    SessionState,
)
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

pytestmark = pytest.mark.unit

ART = ZoneInfo("America/Argentina/Buenos_Aires")
ET = ZoneInfo("America/New_York")

SAMPLE_CATALOG: dict[str, dict[str, Any]] = {
    "GGAL": {"ticker": "GGAL", "asset_type": "STOCK", "yahoo_symbol": "GGAL.BA"},
    "AAPL": {"ticker": "AAPL", "asset_type": "CEDEAR", "yahoo_symbol": "AAPL.BA"},
    "AL30": {"ticker": "AL30", "asset_type": "BOND", "yahoo_symbol": "AL30.BA"},
    "BTC": {"ticker": "BTC", "asset_type": "CRYPTO"},
}


def _art(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=ART)


def _et(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int = 0,
    *,
    fold: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=ET, fold=fold)


# ---------------------------------------------------------------------------
# Layer 1 purity: zero framework, DB, cache, HTTP, or market_data_provider imports
# ---------------------------------------------------------------------------


def test_session_manager_and_data_have_no_forbidden_imports() -> None:
    """Neither direct nor indirect imports may pull in frameworks, HTTP, or market_data_provider."""
    forbidden_roots = {
        "fastapi",
        "starlette",
        "sqlalchemy",
        "redis",
        "httpx",
        "requests",
        "aiohttp",
        "urllib3",
        "pydantic",
        "market_data_provider",
    }
    services_dir = Path(__file__).resolve().parents[2] / "app" / "domain" / "services"
    target_files = [
        services_dir / "market_calendars_data.py",
        services_dir / "session_manager.py",
    ]

    # 1. Static AST check across both files
    for path in target_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    assert not (parts & forbidden_roots), (
                        f"{path.name} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & forbidden_roots), (
                    f"{path.name} imports forbidden module {node.module}"
                )

    # 2. Isolated subprocess runtime check (bypassing app.domain.services.__init__)
    probe = f"""
import importlib.util, sys, types

# Register stub parent packages so relative/absolute intra-module import works
# without triggering app.domain.services.__init__.py.
for pkg in ("app", "app.domain", "app.domain.services"):
    m = types.ModuleType(pkg)
    m.__path__ = []
    sys.modules[pkg] = m

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

load("app.domain.services.market_calendars_data", {str(target_files[0])!r})
load("app.domain.services.session_manager", {str(target_files[1])!r})

loaded = sorted(sys.modules.keys())
print("\\n".join(loaded))
"""
    proc = subprocess.run(  # noqa: S603  # static probe with current Python interpreter
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded_modules = proc.stdout.splitlines()
    for mod in loaded_modules:
        parts = set(mod.split("."))
        assert not (parts & forbidden_roots), f"Forbidden module loaded indirectly: {mod}"


# ---------------------------------------------------------------------------
# Section 1: Calendar resolution precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_calendar", "expected_fallback"),
    [
        # Rule 1: Crypto asset_type or market
        ({"ticker": "BTC", "asset_type": "CRYPTO"}, MarketCalendarId.CRYPTO_24X7, False),
        ({"ticker": "ETH", "asset_type": " defi "}, MarketCalendarId.CRYPTO_24X7, False),
        ({"ticker": "SOL", "market": "binance"}, MarketCalendarId.CRYPTO_24X7, False),
        ({"ticker": "USDT", "market": "COINBASE"}, MarketCalendarId.CRYPTO_24X7, False),
        ({"ticker": "UNI", "market": "DEX"}, MarketCalendarId.CRYPTO_24X7, False),
        # Rule 2: CEDEAR always resolves to BYMA_EQUITY even with US market / symbol
        (
            {"ticker": "AAPL", "asset_type": "CEDEAR", "market": "NASDAQ", "yahoo_symbol": "AAPL"},
            MarketCalendarId.BYMA_EQUITY,
            False,
        ),
        (
            {"ticker": "NVDA", "asset_type": " cedear "},
            MarketCalendarId.BYMA_EQUITY,
            False,
        ),
        # Rule 3: BYMA fixed income
        ({"ticker": "AL30", "asset_type": "BOND"}, MarketCalendarId.BYMA_FIXED_INCOME, False),
        (
            {"ticker": "GD30", "asset_type": "BOND_SOVEREIGN", "market": "BYMA"},
            MarketCalendarId.BYMA_FIXED_INCOME,
            False,
        ),
        (
            {"ticker": "YMCHO", "asset_type": "ON", "market": "MAE"},
            MarketCalendarId.BYMA_FIXED_INCOME,
            False,
        ),
        (
            {"ticker": "S30J6", "asset_type": "LECAP", "market": "  "},
            MarketCalendarId.BYMA_FIXED_INCOME,
            False,
        ),
        # Rule 4: Direct US markets (including non-BYMA bond on NYSE)
        (
            {"ticker": "AAPL", "asset_type": "STOCK", "market": "NASDAQ"},
            MarketCalendarId.US_EQUITIES_23X5,
            False,
        ),
        (
            {"ticker": "SPY", "asset_type": "ETF", "market": "ARCA"},
            MarketCalendarId.US_EQUITIES_23X5,
            False,
        ),
        (
            {"ticker": "TLT", "asset_type": "BOND", "market": "NYSE_ARCA"},
            MarketCalendarId.US_EQUITIES_23X5,
            False,
        ),
        ({"ticker": "MSFT", "market": "US"}, MarketCalendarId.US_EQUITIES_23X5, False),
        # Rule 5: BYMA equity by market or .BA suffix
        (
            {"ticker": "GGAL", "asset_type": "STOCK", "market": "BYMA"},
            MarketCalendarId.BYMA_EQUITY,
            False,
        ),
        (
            {"ticker": "YPFD", "asset_type": "EQUITY", "market": "BCBA"},
            MarketCalendarId.BYMA_EQUITY,
            False,
        ),
        (
            {"ticker": "PAMP", "asset_type": "STOCK", "yahoo_symbol": "PAMP.BA"},
            MarketCalendarId.BYMA_EQUITY,
            False,
        ),
        # Rule 6: Missing asset_type falls back to injected catalog
        ({"ticker": "GGAL"}, MarketCalendarId.BYMA_EQUITY, False),
        ({"ticker": "AAPL"}, MarketCalendarId.BYMA_EQUITY, False),
        ({"ticker": "AL30"}, MarketCalendarId.BYMA_FIXED_INCOME, False),
        ({"ticker": "BTC"}, MarketCalendarId.CRYPTO_24X7, False),
        # Rule 6: Unclassified / CASH / unknown market -> fallback BYMA_EQUITY
        (
            {"ticker": "ARS", "asset_type": "CASH", "market": "BYMA"},
            MarketCalendarId.BYMA_EQUITY,
            True,
        ),
        (
            {"ticker": "VOD", "asset_type": "STOCK", "market": "LSE"},
            MarketCalendarId.BYMA_EQUITY,
            True,
        ),
        ({"ticker": "UNKNOWN_XYZ"}, MarketCalendarId.BYMA_EQUITY, True),
        ({"ticker": "GGAL", "asset_type": "STOCK"}, MarketCalendarId.BYMA_EQUITY, True),
    ],
)
def test_resolve_calendar_precedence_and_fallback(
    kwargs: dict[str, Any],
    expected_calendar: MarketCalendarId,
    expected_fallback: bool,
) -> None:
    manager = MultiCalendarSessionManager(catalog=SAMPLE_CATALOG)
    res = manager.resolve_calendar(**kwargs)
    assert res == CalendarResolution(calendar=expected_calendar, is_fallback=expected_fallback)


# ---------------------------------------------------------------------------
# Section 6: BYMA verification timestamps, seasonal close, overrides, holidays
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("calendar", "at", "expected_state"),
    [
        # BYMA equity regular session on 2026-11-17 (NY in EST -> 10:30-18:00 ART)
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 17, 10, 29, 59), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 17, 10, 30, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 17, 17, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 17, 18, 0, 0), SessionState.CLOSED),
        # BYMA fixed income always closes at 17:00 ART
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2026, 11, 17, 16, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2026, 11, 17, 17, 0, 0), SessionState.CLOSED),
        # BYMA seasonal equity close rule (pre 2026-11-02 and US DST switches in 2027)
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 10, 30, 17, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 2, 17, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2027, 3, 12, 17, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2027, 3, 15, 17, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2027, 11, 5, 17, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2027, 11, 8, 17, 0, 0), SessionState.CORE),
        # BYMA 2026 official holidays (no trading)
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 3, 24, 12, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 6, 15, 12, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 9, 12, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 10, 12, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 23, 12, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 12, 31, 12, 0, 0), SessionState.CLOSED),
        # BYMA 2026 trading days (including settlement-only non-settlement days)
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 3, 23, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 6, 17, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 7, 10, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 6, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 20, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 12, 7, 12, 0, 0), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 12, 24, 12, 0, 0), SessionState.CORE),
        # BYMA half-day 2025-12-24 (15:00 ART close)
        (MarketCalendarId.BYMA_EQUITY, _art(2025, 12, 24, 14, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2025, 12, 24, 15, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2025, 12, 24, 14, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2025, 12, 24, 15, 0, 0), SessionState.CLOSED),
        # BYMA half-day 2026-12-24 (15:00 ART close, observed on Yahoo Finance trades)
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 12, 24, 14, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_EQUITY, _art(2026, 12, 24, 15, 0, 0), SessionState.CLOSED),
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2026, 12, 24, 14, 59, 59), SessionState.CORE),
        (MarketCalendarId.BYMA_FIXED_INCOME, _art(2026, 12, 24, 15, 0, 0), SessionState.CLOSED),
    ],
)
def test_byma_session_boundaries_and_holidays(
    calendar: MarketCalendarId,
    at: datetime,
    expected_state: SessionState,
) -> None:
    manager = MultiCalendarSessionManager()
    info = manager.get_session(calendar, at=at)
    assert info.state is expected_state
    assert info.calendar is calendar


def test_byma_cedear_uses_byma_equity_session() -> None:
    manager = MultiCalendarSessionManager(catalog=SAMPLE_CATALOG)
    info = manager.get_asset_session("AAPL", at=_art(2026, 11, 17, 17, 30, 0))
    assert info.calendar is MarketCalendarId.BYMA_EQUITY
    assert info.state is SessionState.CORE
    assert info.session_open_local == "10:30"
    assert info.session_close_local == "18:00"


def test_byma_equity_close_override_applies_only_within_inclusive_range() -> None:
    config = SessionConfig(
        byma_equity_close_overrides=((date(2027, 4, 5), date(2027, 4, 7), time(18, 0)),)
    )
    manager = MultiCalendarSessionManager(config=config)

    # 2027-04 is during US EDT, so default BYMA close is 17:00
    assert (
        manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2027, 4, 2, 17, 30)).state
        is SessionState.CLOSED
    )
    assert (
        manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2027, 4, 5, 17, 30)).state
        is SessionState.CORE
    )
    assert (
        manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2027, 4, 7, 17, 59, 59)).state
        is SessionState.CORE
    )
    assert (
        manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2027, 4, 7, 18, 0, 0)).state
        is SessionState.CLOSED
    )
    assert (
        manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2027, 4, 8, 17, 0, 0)).state
        is SessionState.CLOSED
    )


# ---------------------------------------------------------------------------
# Section 6: US 23/5 effective date, sessions, holidays, early closes, DST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "expected_state"),
    [
        # Pre-effective-date (before 2026-12-06T21:00 ET): OVERNIGHT/MAINTENANCE are CLOSED
        (_et(2026, 12, 2, 20, 0, 0), SessionState.CLOSED),
        (_et(2026, 12, 3, 21, 0, 0), SessionState.CLOSED),
        (_et(2026, 12, 4, 2, 0, 0), SessionState.CLOSED),
        # Exact effective boundary
        (_et(2026, 12, 6, 20, 59, 59), SessionState.CLOSED),
        (_et(2026, 12, 6, 21, 0, 0), SessionState.OVERNIGHT),
        (_et(2026, 12, 7, 20, 0, 0), SessionState.MAINTENANCE),
        # Regular US 23/5 week around MLK Day 2027-01-18
        (_et(2027, 1, 15, 19, 59, 59), SessionState.POST_MARKET),
        (_et(2027, 1, 15, 20, 0, 0), SessionState.CLOSED),
        (_et(2027, 1, 17, 21, 0, 0), SessionState.CLOSED),
        (_et(2027, 1, 18, 21, 0, 0), SessionState.OVERNIGHT),
        (_et(2027, 1, 19, 3, 59, 59), SessionState.OVERNIGHT),
        (_et(2027, 1, 19, 4, 0, 0), SessionState.PRE_MARKET),
        (_et(2027, 1, 19, 9, 30, 0), SessionState.CORE),
        (_et(2027, 1, 19, 16, 0, 0), SessionState.POST_MARKET),
        (_et(2027, 1, 19, 20, 0, 0), SessionState.MAINTENANCE),
        (_et(2027, 1, 19, 21, 0, 0), SessionState.OVERNIGHT),
        # Early close days: Black Friday 2027-11-26 and Christmas Eve 2026-12-24
        (_et(2027, 11, 26, 12, 59, 59), SessionState.CORE),
        (_et(2027, 11, 26, 13, 0, 0), SessionState.POST_MARKET),
        (_et(2027, 11, 26, 17, 0, 0), SessionState.CLOSED),
        (_et(2027, 11, 26, 21, 0, 0), SessionState.CLOSED),
        (_et(2026, 12, 24, 17, 0, 0), SessionState.CLOSED),
        # US observed holidays & 2027-12-31 trading day
        (_et(2025, 1, 9, 12, 0, 0), SessionState.CLOSED),
        (_et(2026, 7, 3, 12, 0, 0), SessionState.CLOSED),
        (_et(2027, 6, 18, 12, 0, 0), SessionState.CLOSED),
        (_et(2027, 7, 5, 12, 0, 0), SessionState.CLOSED),
        (_et(2027, 12, 24, 12, 0, 0), SessionState.CLOSED),
        (_et(2027, 12, 31, 12, 0, 0), SessionState.CORE),
    ],
)
def test_us_23x5_sessions_effective_date_holidays_and_early_closes(
    at: datetime,
    expected_state: SessionState,
) -> None:
    manager = MultiCalendarSessionManager()
    info = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=at)
    assert info.state is expected_state


def test_us_overnight_disabled_collapses_overnight_and_maintenance() -> None:
    manager = MultiCalendarSessionManager(config=SessionConfig(us_overnight_enabled=False))
    assert (
        manager.get_session(MarketCalendarId.US_EQUITIES_23X5, _et(2027, 1, 19, 20, 30)).state
        is SessionState.CLOSED
    )
    assert (
        manager.get_session(MarketCalendarId.US_EQUITIES_23X5, _et(2027, 1, 19, 21, 30)).state
        is SessionState.CLOSED
    )
    assert (
        manager.get_session(MarketCalendarId.US_EQUITIES_23X5, _et(2027, 1, 19, 10, 0)).state
        is SessionState.CORE
    )


def test_us_dst_spring_forward_and_fall_back_transitions() -> None:
    manager = MultiCalendarSessionManager()

    # Spring Forward 2027 (Sun 2027-03-14): 48h weekend
    fri_spring = _et(2027, 3, 12, 20, 0, 0)
    spring_info = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=fri_spring)
    assert spring_info.state is SessionState.CLOSED
    assert spring_info.next_transition_at == datetime(2027, 3, 15, 1, 0, tzinfo=UTC)
    assert spring_info.next_state is SessionState.OVERNIGHT
    assert spring_info.next_transition_at - fri_spring.astimezone(UTC) == timedelta(hours=48)

    # Fall Back 2027 (Sun 2027-11-07): 50h weekend
    fri_fall = _et(2027, 11, 5, 20, 0, 0)
    fall_info = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=fri_fall)
    assert fall_info.state is SessionState.CLOSED
    assert fall_info.next_transition_at == datetime(2027, 11, 8, 2, 0, tzinfo=UTC)
    assert fall_info.next_state is SessionState.OVERNIGHT
    assert fall_info.next_transition_at - fri_fall.astimezone(UTC) == timedelta(hours=50)

    # Ambiguous hour 2027-11-07 01:30 EDT (fold=0) and EST (fold=1) -> both CLOSED
    amb_edt = _et(2027, 11, 7, 1, 30, 0, fold=0)
    amb_est = _et(2027, 11, 7, 1, 30, 0, fold=1)
    assert amb_edt.utcoffset() == timedelta(hours=-4)
    assert amb_est.utcoffset() == timedelta(hours=-5)
    assert (
        manager.get_session(MarketCalendarId.US_EQUITIES_23X5, amb_edt).state is SessionState.CLOSED
    )
    assert (
        manager.get_session(MarketCalendarId.US_EQUITIES_23X5, amb_est).state is SessionState.CLOSED
    )


# ---------------------------------------------------------------------------
# Crypto, completeness, contract semantics, clock, overrides, warning
# ---------------------------------------------------------------------------


def test_crypto_continuous_and_no_transition() -> None:
    manager = MultiCalendarSessionManager()
    info = manager.get_session(
        MarketCalendarId.CRYPTO_24X7, at=datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    )
    assert info == SessionInfo(
        calendar=MarketCalendarId.CRYPTO_24X7,
        state=SessionState.CONTINUOUS_24X7,
        is_trading_active=True,
        expects_new_prices=True,
        next_transition_at=None,
        next_state=None,
        session_open_local=None,
        session_close_local=None,
        calendar_data_complete=True,
    )
    assert (
        manager.next_transition(
            MarketCalendarId.CRYPTO_24X7, datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        )
        is None
    )


def test_is_trading_active_vs_expects_new_prices_contract() -> None:
    manager = MultiCalendarSessionManager()

    # Extended US sessions: expects_new_prices=True, is_trading_active=False
    for moment, expected_state in [
        (_et(2027, 1, 19, 2, 0), SessionState.OVERNIGHT),
        (_et(2027, 1, 19, 7, 0), SessionState.PRE_MARKET),
        (_et(2027, 1, 19, 18, 0), SessionState.POST_MARKET),
    ]:
        info = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=moment)
        assert info.state is expected_state
        assert info.is_trading_active is False
        assert info.expects_new_prices is True
        assert manager.expects_new_prices(MarketCalendarId.US_EQUITIES_23X5, at=moment) is True

    # Core session: both True
    core = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=_et(2027, 1, 19, 12, 0))
    assert core.is_trading_active is True
    assert core.expects_new_prices is True

    # Maintenance and Closed: both False
    for moment, expected_state in [
        (_et(2027, 1, 19, 20, 30), SessionState.MAINTENANCE),
        (_et(2027, 1, 16, 12, 0), SessionState.CLOSED),
    ]:
        info = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, at=moment)
        assert info.state is expected_state
        assert info.is_trading_active is False
        assert info.expects_new_prices is False
        assert manager.expects_new_prices(MarketCalendarId.US_EQUITIES_23X5, at=moment) is False


def test_calendar_data_completeness_and_algorithmic_fallback() -> None:
    manager = MultiCalendarSessionManager()

    assert (
        manager.get_session(
            MarketCalendarId.BYMA_EQUITY, _art(2026, 11, 17, 12, 0)
        ).calendar_data_complete
        is True
    )
    assert (
        manager.get_session(
            MarketCalendarId.BYMA_EQUITY, _art(2027, 5, 10, 12, 0)
        ).calendar_data_complete
        is False
    )
    assert (
        manager.get_session(
            MarketCalendarId.US_EQUITIES_23X5, _et(2027, 5, 10, 12, 0)
        ).calendar_data_complete
        is True
    )

    # Year 2030 outside tabulated range: never raises, algorithmic fallback active
    us_2030_jul4 = manager.get_session(MarketCalendarId.US_EQUITIES_23X5, _et(2030, 7, 4, 12, 0))
    assert us_2030_jul4.calendar_data_complete is False
    assert us_2030_jul4.state is SessionState.CLOSED

    # Algorithmic US rule: New Year's Day on Saturday (2028-01-01, 2033-01-01) is NOT shifted to Dec 31
    assert manager.is_trading_day(MarketCalendarId.US_EQUITIES_23X5, date(2032, 12, 31)) is True
    # Algorithmic BYMA 2030 fixed holiday (May 25, 2030 is Saturday; July 9, 2030 is Tuesday)
    byma_2030_jul9 = manager.get_session(MarketCalendarId.BYMA_EQUITY, _art(2030, 7, 9, 12, 0))
    assert byma_2030_jul9.calendar_data_complete is False
    assert byma_2030_jul9.state is SessionState.CLOSED


def test_injected_clock_holiday_overrides_and_naive_datetime_rejection() -> None:
    fixed_now = _art(2026, 11, 17, 12, 0, 0)
    manager = MultiCalendarSessionManager(
        clock=lambda: fixed_now,
        holiday_overrides={MarketCalendarId.BYMA_EQUITY: frozenset({date(2026, 11, 17)})},
    )
    assert manager.get_session(MarketCalendarId.BYMA_EQUITY).state is SessionState.CLOSED
    # Override scoped to BYMA_EQUITY does not close BYMA_FIXED_INCOME unless specified
    assert manager.get_session(MarketCalendarId.BYMA_FIXED_INCOME).state is SessionState.CORE

    naive = datetime(2026, 11, 17, 12, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        manager.get_session(MarketCalendarId.BYMA_EQUITY, at=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        manager.expects_new_prices(MarketCalendarId.BYMA_EQUITY, at=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        manager.next_transition(MarketCalendarId.BYMA_EQUITY, at=naive)

    bad_clock_mgr = MultiCalendarSessionManager(clock=lambda: naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        bad_clock_mgr.get_session(MarketCalendarId.BYMA_EQUITY)


def test_next_year_calendar_table_completeness_warns_without_failing() -> None:
    """Section 4: emit a warning (without failing) if next year is missing from complete years."""
    next_year = date.today().year + 1
    if next_year not in BYMA_COMPLETE_YEARS:
        warnings.warn(
            f"BYMA official holiday calendar for {next_year} is not yet loaded.",
            UserWarning,
            stacklevel=1,
        )
    if next_year not in US_COMPLETE_YEARS:
        warnings.warn(
            f"US official holiday calendar for {next_year} is not yet loaded.",
            UserWarning,
            stacklevel=1,
        )


def test_delegated_calendar_services_share_single_holiday_source() -> None:
    """BYMACalendarService and MarketCalendarService delegate to MultiCalendarSessionManager."""
    from app.domain.models.calendar import MarketExchange
    from app.domain.services.calendar_service import MarketCalendarService
    from app.domain.services.market_scheduler import BYMACalendarService

    byma = BYMACalendarService()
    market_cal = MarketCalendarService()

    # BYMA 2026 spec deltas: 06-17 & 11-20 are trading; 06-15, 11-09, 11-10, 11-23, 12-31 closed
    for trading_d in (date(2026, 6, 17), date(2026, 11, 20)):
        assert byma.is_trading_day(trading_d) is True
        assert market_cal.is_market_open(MarketExchange.BYMA, trading_d) is True

    for closed_d in (
        date(2026, 6, 15),
        date(2026, 11, 9),
        date(2026, 11, 10),
        date(2026, 11, 23),
        date(2026, 12, 31),
    ):
        assert byma.is_trading_day(closed_d) is False
        assert market_cal.is_market_open(MarketExchange.BYMA, closed_d) is False

    # US 2026-07-03 observed holiday reflected through MarketCalendarService
    assert market_cal.is_market_open(MarketExchange.NYSE, date(2026, 7, 3)) is False
    assert market_cal.is_market_open(MarketExchange.NASDAQ, date(2027, 12, 31)) is True


# ---------------------------------------------------------------------------
# Section 6: Hypothesis property-based tests
# ---------------------------------------------------------------------------

_AWARE_UTC_DATETIMES = st.datetimes(
    min_value=datetime(2024, 1, 1, 0, 0, 0),
    max_value=datetime(2030, 12, 31, 23, 59, 59),
    timezones=st.just(UTC),
)
_ALL_CALENDARS = st.sampled_from(list(MarketCalendarId))
_BOUNDED_CALENDARS = st.sampled_from(
    [
        MarketCalendarId.BYMA_EQUITY,
        MarketCalendarId.BYMA_FIXED_INCOME,
        MarketCalendarId.US_EQUITIES_23X5,
    ]
)


@hypothesis_settings(max_examples=120, deadline=None)
@given(calendar=_ALL_CALENDARS, moment=_AWARE_UTC_DATETIMES)
def test_property_timezone_invariance(calendar: MarketCalendarId, moment: datetime) -> None:
    """Expressing the same instant in UTC, ART, or ET produces the exact same SessionInfo."""
    manager = MultiCalendarSessionManager()
    res_utc = manager.get_session(calendar, moment)
    res_art = manager.get_session(calendar, moment.astimezone(ART))
    res_et = manager.get_session(calendar, moment.astimezone(ET))
    assert res_utc == res_art == res_et


@hypothesis_settings(max_examples=120, deadline=None)
@given(
    calendar=_BOUNDED_CALENDARS,
    moment=_AWARE_UTC_DATETIMES,
    fraction=st.floats(min_value=0.0001, max_value=0.9999),
)
def test_property_next_transition_is_exact_partition_boundary(
    calendar: MarketCalendarId,
    moment: datetime,
    fraction: float,
) -> None:
    """
    If next_transition_at == T:
    - T > moment and T is UTC
    - state(T - 1us) == state(moment)
    - state(T) == next_state != state(moment)
    - any sampled instant inside [moment, T) keeps state(moment)
    """
    manager = MultiCalendarSessionManager()
    info = manager.get_session(calendar, moment)
    assert info.next_transition_at is not None
    assert info.next_state is not None

    transition_at = info.next_transition_at
    assert transition_at > moment
    assert transition_at.utcoffset() == timedelta(0)

    just_before = transition_at - timedelta(microseconds=1)
    assert manager.get_session(calendar, just_before).state is info.state

    at_transition = manager.get_session(calendar, transition_at)
    assert at_transition.state is info.next_state
    assert at_transition.state is not info.state

    span_us = int((transition_at - moment).total_seconds() * 1_000_000)
    if span_us > 1:
        offset_us = max(1, min(span_us - 1, int(span_us * fraction)))
        sampled = moment + timedelta(microseconds=offset_us)
        assert manager.get_session(calendar, sampled).state is info.state


@hypothesis_settings(max_examples=100, deadline=None)
@given(
    calendar=st.sampled_from([MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME]),
    base_date=st.dates(min_value=date(2024, 1, 1), max_value=date(2030, 12, 31)).filter(
        lambda d: d.weekday() >= 5
    ),
    hour=st.integers(min_value=0, max_value=23),
    minute=st.integers(min_value=0, max_value=59),
    second=st.integers(min_value=0, max_value=59),
)
def test_property_byma_weekends_are_always_closed(
    calendar: MarketCalendarId,
    base_date: date,
    hour: int,
    minute: int,
    second: int,
) -> None:
    """Every Saturday and Sunday instant in ART is CLOSED for BYMA calendars."""
    manager = MultiCalendarSessionManager()
    moment = datetime(
        base_date.year, base_date.month, base_date.day, hour, minute, second, tzinfo=ART
    )
    info = manager.get_session(calendar, moment)
    assert info.state is SessionState.CLOSED
    assert info.is_trading_active is False
    assert info.expects_new_prices is False
