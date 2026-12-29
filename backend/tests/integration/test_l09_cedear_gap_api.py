"""
Integration tests for L-09 Tanda 3: GET /api/v1/market/cedear-gaps, /api/v1/market/live-quotes
(overnight_gap + sessions), numeric JSON serialization, error resilience, and end-to-end
isolation between US USD prices and MarketPriceSync ARS holdings.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.domain.services import market_data_provider as mdp
from app.domain.services.cedear_overnight_gap import CedearOvernightGapCalculator
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_data_provider import PublicMarket10YProvider as Provider
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from app.services.market_price_sync import MarketPriceSync
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

BYMA_OPEN_UTC = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)  # Tue 14:00 ART (CORE)
BYMA_CLOSE_OBS_UTC = datetime(2026, 12, 22, 21, 25, tzinfo=UTC)  # Tue 18:25 ART (close+25m)
US_POST_UTC = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)  # Tue 19:00 ART / 17:00 ET (POST)
US_OVERNIGHT_UTC = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)  # Wed 00:00 ART / Tue 22:00 ET


def _assert_json_number(value: Any, name: str) -> None:
    assert isinstance(value, int | float) and not isinstance(value, bool), (
        f"{name} must be a JSON number, got {type(value).__name__}: {value!r}"
    )
    assert math.isfinite(float(value)), f"{name} must be finite, got {value!r}"


@pytest.fixture
def market_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Isolated provider state with forbidden outbound HTTP (zero calls allowed)."""
    state: dict[str, Any] = {"now": US_POST_UTC, "http_calls": 0}

    def forbidden_http(*_args: Any, **_kwargs: Any) -> Any:
        state["http_calls"] += 1
        raise AssertionError("Read endpoints must never perform outbound HTTP calls")

    monkeypatch.setattr(mdp.httpx, "AsyncClient", forbidden_http)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: state["now"]))
    monkeypatch.setattr(Provider, "FRESHNESS_POLICY", FreshnessPolicy(90.0, 600.0))
    monkeypatch.setattr(Provider, "_CEDEAR_GAP_CALCULATOR", CedearOvernightGapCalculator())
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_BARS_CACHE", {})
    monkeypatch.setattr(Provider, "_BARS_FAILURE_MARKS", {})
    monkeypatch.setattr(Provider, "_FX_STATE", (1751.30, 1700.0))
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", US_POST_UTC - timedelta(seconds=30))
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", BYMA_CLOSE_OBS_UTC)
    monkeypatch.setattr(Provider, "_STATE_STORE", None)
    monkeypatch.setattr(Provider, "_COORDINATOR", None)
    return state


def _seed_post_market_state(state: dict[str, Any]) -> None:
    now = state["now"]
    Provider._REAL_PRICES.update(
        {
            "NVDA": {
                "price": 10370.0,
                "previous_close": 10300.0,
                "source": "YAHOO_LIVE",
                "observed_at": BYMA_CLOSE_OBS_UTC.isoformat(),
                "session_date": "2026-12-22",
            },
            "SPY": {
                "price": 21680.0,
                "previous_close": 21600.0,
                "source": "YAHOO_LIVE",
                "observed_at": BYMA_CLOSE_OBS_UTC.isoformat(),
                "session_date": "2026-12-22",
            },
            "GGAL": {
                "price": 6200.0,
                "previous_close": 6100.0,
                "source": "YAHOO_LIVE",
                "observed_at": BYMA_CLOSE_OBS_UTC.isoformat(),
                "session_date": "2026-12-22",
            },
        }
    )
    Provider._US_PRICES.update(
        {
            "NVDA": {
                "price": 141.83,
                "market_time": datetime(2026, 12, 22, 21, 55, tzinfo=UTC).isoformat(),
                "observed_at": (now - timedelta(seconds=20)).isoformat(),
                "session": "POST_MARKET",
                "source": "YAHOO_US_LIVE",
            },
            "SPY": {
                "price": 740.23,
                "market_time": datetime(2026, 12, 22, 21, 55, tzinfo=UTC).isoformat(),
                "observed_at": (now - timedelta(seconds=20)).isoformat(),
                "session": "POST_MARKET",
                "source": "YAHOO_US_LIVE",
            },
        }
    )
    Provider._FX_STATE = (1751.30, 1700.0)
    Provider._FX_LAST_UPDATE_AT = now - timedelta(seconds=30)
    # Mark all keys fresh so /live-quotes doesn't attempt HTTP in single-process mode
    from app.domain.services.session_manager import MarketCalendarId

    mgr = Provider._session_manager()
    Provider._SYNC_MARKS["FX"] = (
        now,
        mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=now).state,
        True,
    )
    for inst in Provider._universe_targets():
        cal = Provider._resolve_instrument_calendar(mgr, inst)
        Provider._SYNC_MARKS[inst["ticker"]] = (now, mgr.get_session(cal, at=now).state, True)
    us_st = mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=now).state
    for sym in Provider._us_underlying_symbols():
        Provider._SYNC_MARKS[f"US:{sym}"] = (now, us_st, True)


async def test_cedear_gaps_endpoint_public_zero_http_and_exact_post_market_numbers(
    async_client: httpx.AsyncClient, market_env: dict[str, Any]
) -> None:
    _seed_post_market_state(market_env)

    resp = await async_client.get("/api/v1/market/cedear-gaps")

    assert resp.status_code == 200
    assert market_env["http_calls"] == 0
    body = resp.json()
    assert body["success"] is True
    assert body["meta"]["request_id"]
    data = body["data"]
    assert data["informational_only"] is True
    assert set(data["sessions"].keys()) == {
        "BYMA_EQUITY",
        "BYMA_FIXED_INCOME",
        "US_EQUITIES_23X5",
    }
    nvda = data["gaps"]["NVDA"]
    assert nvda["gap_reason"] is None
    assert nvda["theoretical_price_ars"] == 10349.45
    assert nvda["gap_nominal_ars"] == -20.55
    assert nvda["gap_pct"] == -0.2
    assert nvda["overnight_source_available"] is True
    assert nvda["us_price_session"] == "POST_MARKET"
    assert nvda["us_current_session"] == "POST_MARKET"
    for key in (
        "theoretical_price_ars",
        "gap_nominal_ars",
        "gap_pct",
        "byma_close_ars",
        "us_price_usd",
        "ccl_rate",
        "ratio",
    ):
        _assert_json_number(nvda[key], key)

    spy = data["gaps"]["SPY"]
    assert spy["gap_reason"] is None
    assert spy["theoretical_price_ars"] == 21606.08
    assert spy["gap_pct"] == -0.34
    _assert_json_number(spy["theoretical_price_ars"], "spy.theoretical_price_ars")
    _assert_json_number(spy["gap_pct"], "spy.gap_pct")


async def test_live_quotes_includes_overnight_gap_for_cedears_and_sessions_in_root(
    async_client: httpx.AsyncClient, market_env: dict[str, Any]
) -> None:
    _seed_post_market_state(market_env)

    resp = await async_client.get("/api/v1/market/live-quotes")

    assert resp.status_code == 200
    assert market_env["http_calls"] == 0
    data = resp.json()["data"]
    assert data["sessions"]["BYMA_EQUITY"] == {"state": "CLOSED", "is_trading_active": False}
    assert data["sessions"]["US_EQUITIES_23X5"]["state"] == "POST_MARKET"

    by_ticker = {q["ticker"]: q for q in data["quotes"]}
    assert "overnight_gap" not in by_ticker["GGAL"]
    assert "overnight_gap" not in by_ticker["AL30"]
    nvda_gap = by_ticker["NVDA"]["overnight_gap"]
    assert nvda_gap["theoretical_price_ars"] == 10349.45
    assert nvda_gap["gap_pct"] == -0.2
    _assert_json_number(nvda_gap["theoretical_price_ars"], "live.theoretical_price_ars")
    _assert_json_number(nvda_gap["gap_pct"], "live.gap_pct")


async def test_api_scenarios_byma_open_overnight_no_ccl_stale_ccl_no_byma_close_and_not_after(
    async_client: httpx.AsyncClient, market_env: dict[str, Any]
) -> None:
    # 1. BYMA open (Tue 14:00 ART) -> BYMA_MARKET_OPEN
    market_env["now"] = BYMA_OPEN_UTC
    _seed_post_market_state(market_env)
    r_open = await async_client.get("/api/v1/market/cedear-gaps")
    assert r_open.status_code == 200
    assert r_open.json()["data"]["gaps"]["NVDA"]["gap_reason"] == "BYMA_MARKET_OPEN"
    assert r_open.json()["data"]["gaps"]["NVDA"]["gap_pct"] is None

    # 2. US OVERNIGHT (Tue 22:00 ET) with 19:55 ET POST_MARKET price fetched 60s ago -> calculates gap
    market_env["now"] = US_OVERNIGHT_UTC
    _seed_post_market_state(market_env)
    Provider._US_PRICES["NVDA"] = {
        "price": 141.83,
        "market_time": datetime(2026, 12, 23, 0, 55, tzinfo=UTC).isoformat(),  # 19:55 ET
        "observed_at": (US_OVERNIGHT_UTC - timedelta(seconds=60)).isoformat(),
        "session": "POST_MARKET",
        "source": "YAHOO_US_LIVE",
    }
    Provider._FX_LAST_UPDATE_AT = US_OVERNIGHT_UTC - timedelta(seconds=60)
    r_over = await async_client.get("/api/v1/market/cedear-gaps")
    over_nvda = r_over.json()["data"]["gaps"]["NVDA"]
    assert over_nvda["gap_reason"] is None
    assert over_nvda["gap_pct"] == -0.2
    assert over_nvda["us_price_session"] == "POST_MARKET"
    assert over_nvda["us_current_session"] == "OVERNIGHT"
    assert over_nvda["overnight_source_available"] is False

    # 3. No real CCL -> NO_REAL_CCL
    Provider._FX_LAST_UPDATE_AT = None
    r_no_ccl = await async_client.get("/api/v1/market/cedear-gaps")
    assert r_no_ccl.json()["data"]["gaps"]["NVDA"]["gap_reason"] == "NO_REAL_CCL"

    # 4. Stale CCL (601s) -> STALE_CCL
    Provider._FX_LAST_UPDATE_AT = US_OVERNIGHT_UTC - timedelta(seconds=601)
    r_stale_ccl = await async_client.get("/api/v1/market/cedear-gaps")
    assert r_stale_ccl.json()["data"]["gaps"]["NVDA"]["gap_reason"] == "STALE_CCL"

    # 5. No real BYMA close (missing session_date, e.g. Google fallback) -> NO_REAL_BYMA_CLOSE
    Provider._FX_LAST_UPDATE_AT = US_OVERNIGHT_UTC - timedelta(seconds=30)
    Provider._REAL_PRICES["NVDA"] = {
        "price": 10370.0,
        "previous_close": 10300.0,
        "source": "GOOGLE_BCBA_LIVE",
        "observed_at": BYMA_CLOSE_OBS_UTC.isoformat(),
        "session_date": None,
    }
    r_no_close = await async_client.get("/api/v1/market/cedear-gaps")
    assert r_no_close.json()["data"]["gaps"]["NVDA"]["gap_reason"] == "NO_REAL_BYMA_CLOSE"

    # 6. US price not after BYMA close (21:00Z <= 21:00Z) -> US_PRICE_NOT_AFTER_BYMA_CLOSE
    market_env["now"] = US_POST_UTC
    _seed_post_market_state(market_env)
    Provider._US_PRICES["NVDA"]["market_time"] = datetime(
        2026, 12, 22, 21, 0, tzinfo=UTC
    ).isoformat()
    r_not_after = await async_client.get("/api/v1/market/cedear-gaps")
    assert (
        r_not_after.json()["data"]["gaps"]["NVDA"]["gap_reason"] == "US_PRICE_NOT_AFTER_BYMA_CLOSE"
    )


async def test_ratio_suspect_logs_once_across_live_quotes_and_cedear_gaps(
    async_client: httpx.AsyncClient,
    market_env: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_post_market_state(market_env)
    Provider._US_PRICES["SPY"]["price"] = 2000.0  # triggers RATIO_SUSPECT
    caplog.set_level(logging.WARNING, logger="investai.cedear_gap")

    r1 = await async_client.get("/api/v1/market/cedear-gaps")
    r2 = await async_client.get("/api/v1/market/live-quotes?category=CEDEAR")

    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["data"]["gaps"]["SPY"]["gap_reason"] == "RATIO_SUSPECT"
    spy_live = next(q for q in r2.json()["data"]["quotes"] if q["ticker"] == "SPY")
    assert spy_live["overnight_gap"]["gap_reason"] == "RATIO_SUSPECT"
    warnings = [rec for rec in caplog.records if "cedear_gap_ratio_suspect" in rec.getMessage()]
    assert len(warnings) == 1


async def test_live_quotes_succeeds_without_overnight_gap_if_calculator_raises(
    async_client: httpx.AsyncClient,
    market_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_post_market_state(market_env)

    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected gap error")

    monkeypatch.setattr(Provider, "compute_cedear_gap_payload", broken)
    caplog.set_level(logging.ERROR)

    resp = await async_client.get("/api/v1/market/live-quotes?category=CEDEAR")

    assert resp.status_code == 200
    quotes = resp.json()["data"]["quotes"]
    assert quotes
    assert all("overnight_gap" not in q for q in quotes)
    assert "unexpected gap error" in caplog.text


async def test_end_to_end_us_aapl_230_usd_never_overwrites_ars_20000_holding(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterio 10 end-to-end: AAPL 230 USD in US + 20000 ARS in BYMA keeps holding at 20000."""
    from app.infrastructure.market_data import ssrf_guard

    t_now = US_POST_UTC
    monkeypatch.setattr(ssrf_guard, "validate_url_against_ssrf", lambda url, dns_resolver=None: url)
    monkeypatch.setattr(Provider, "_CLOCK", staticmethod(lambda: t_now))
    monkeypatch.setattr(Provider, "_LIVE_STATE", {})
    monkeypatch.setattr(Provider, "_REAL_PRICES", {})
    monkeypatch.setattr(Provider, "_US_PRICES", {})
    monkeypatch.setattr(Provider, "_US_RANGE_FALLBACK", set())
    monkeypatch.setattr(Provider, "_SESSION_OPEN", {})
    monkeypatch.setattr(Provider, "_SYNC_MARKS", {})
    monkeypatch.setattr(Provider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(Provider, "_STATE_STORE", None)
    monkeypatch.setattr(
        mdp,
        "BYMA_CURATED_UNIVERSE_CATALOG",
        [
            {
                "ticker": "AAPL",
                "name": "Apple Inc. (CEDEAR 20:1)",
                "asset_type": "CEDEAR",
                "currency": "ARS",
                "yahoo_symbol": "AAPL.BA",
                "target_price": 15000.0,
            }
        ],
    )
    monkeypatch.setattr(
        mdp,
        "BYMA_CURATED_UNIVERSE_MAP",
        {"AAPL": dict(mdp.BYMA_CURATED_UNIVERSE_CATALOG[0])},
    )

    class _Resp:
        def __init__(self, payload: Any) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _Http:
        async def __aenter__(self) -> _Http:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def get(self, url: str, **_kwargs: Any) -> _Resp:
            if "dolarapi.com" in url:
                return _Resp(
                    [
                        {"casa": "contadoconliqui", "venta": 1750.0},
                        {"casa": "bolsa", "venta": 1700.0},
                    ]
                )
            if "AAPL.BA" in url:
                day_ts = int(datetime(2026, 12, 22, 13, 30, tzinfo=UTC).timestamp())
                return _Resp(
                    {
                        "chart": {
                            "result": [
                                {
                                    "meta": {"regularMarketPrice": 20000.0},
                                    "timestamp": [day_ts],
                                    "indicators": {
                                        "quote": [{"open": [19900.0], "close": [20000.0]}]
                                    },
                                }
                            ]
                        }
                    }
                )
            if "includePrePost=true" in url:
                pt = int(datetime(2026, 12, 22, 21, 55, tzinfo=UTC).timestamp())
                return _Resp(
                    {
                        "chart": {
                            "result": [
                                {
                                    "meta": {},
                                    "timestamp": [pt],
                                    "indicators": {"quote": [{"close": [230.0]}]},
                                }
                            ]
                        }
                    }
                )
            raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(mdp.httpx, "AsyncClient", lambda *_a, **_k: _Http())

    # Seed user, asset, portfolio, holding in DB
    uid = uuid.uuid4()
    pid = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            UserModel(
                id=uid,
                email=f"l09-iso-{uid.hex[:8]}@investai.internal",
                hashed_password="x",
                full_name="Tester",
                role=UserRole.TRADER,
                is_active=True,
            )
        )
        existing_asset = await session.scalar(select(AssetModel).where(AssetModel.ticker == "AAPL"))
        if existing_asset is None:
            session.add(
                AssetModel(
                    ticker="AAPL",
                    name="Apple Inc.",
                    asset_type="CEDEAR",
                    currency="ARS",
                    sector="TECHNOLOGY",
                    market="BYMA",
                    market_calendar="BYMA_EQUITY",
                    price_unit=1,
                    cedear_ratio=Decimal("20"),
                    underlying_ticker="AAPL",
                )
            )
        session.add(
            PortfolioModel(
                id=pid,
                user_id=str(uid),
                name="CEDEAR Isolation",
                cash_balance_ars=Decimal("0"),
                cash_balance_usd=Decimal("0"),
            )
        )
        await session.flush()
        session.add(
            HoldingModel(
                portfolio_id=pid,
                asset_ticker="AAPL",
                quantity=Decimal("10"),
                average_buy_price=Decimal("18000"),
                current_price=Decimal("19000"),
            )
        )
        await session.commit()

    # Run leader download + MarketPriceSync
    await Provider._download_quotes_if_due(force=True)
    assert Provider._US_PRICES["AAPL"]["price"] == 230.0
    snap = Provider.build_snapshot()
    assert snap.real_prices["AAPL"]["price"] == 20000.0

    async with session_factory() as session:
        await MarketPriceSync.persist_in_session(session, snap.real_prices)

    async with session_factory() as session:
        holding = await session.scalar(
            select(HoldingModel).where(
                HoldingModel.portfolio_id == pid, HoldingModel.asset_ticker == "AAPL"
            )
        )
        assert holding is not None
        assert holding.current_price == Decimal("20000.00000000")
