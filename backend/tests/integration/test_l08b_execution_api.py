"""
Integration tests for L-08b T-08b.2:
- Criterion 1: Server-side execution price on MARKET (ignores invented client price)
- Criterion 2: 100% bonds without real source (MARKET 409, LIMIT 201 -> execute 409, PENDING -> 409)
- Criterion 3: Mixed ARS/USD rebalance (no persistence for non-executable lines, per-currency liquidity,
  dry_run=false rejects custom_prices/fx_ccl, 409 when real CCL missing) & LIMIT crossing
- Criterion 4: Closed market, pre-open/None market_time, holiday, live-quotes new fields
- All 6 rejections, exact messages, exact priority order, and zero mutation on rejection
- Removal of cash_balance_ars / cash_balance_usd from PATCH and PUT /portfolios/{id}
- Follower sync_shared_state_if_stale() on /execute and PATCH -> FILLED
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.session_manager import ART_TZ
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from app.services.market_price_sync import MarketPriceSync
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Tuesday 2026-12-22 14:00 ART (BYMA open)
OPEN_ART = datetime(2026, 12, 22, 14, 0, 0, tzinfo=ART_TZ)
OPEN_UTC = OPEN_ART.astimezone(UTC)


@pytest.fixture(autouse=True)
def _isolate_market_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_LIVE_STATE", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_SESSION_OPEN", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (1668.8, 1581.1))
    monkeypatch.setattr(PublicMarket10YProvider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_STATE_STORE", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_COORDINATOR", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "FRESHNESS_POLICY", FreshnessPolicy())
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: OPEN_UTC))


def _seed_real_price(
    ticker: str,
    price: float,
    *,
    observed_at: datetime = OPEN_UTC,
    market_time: datetime | None = OPEN_UTC,
    source: str = "YAHOO_LIVE",
) -> None:
    PublicMarket10YProvider._REAL_PRICES[ticker.upper()] = {
        "price": price,
        "previous_close": price,
        "source": source,
        "observed_at": observed_at.isoformat(),
        "market_time": market_time.isoformat() if market_time is not None else None,
    }


def _seed_live_fx(monkeypatch: pytest.MonkeyPatch, ccl: float = 1750.0) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (ccl, ccl - 50.0))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", OPEN_UTC)


async def _create_trader(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, dict[str, str]]:
    user_uuid = uuid.uuid4()
    email = f"exec_{user_uuid.hex[:8]}@test.com"
    async with session_factory() as session:
        user = UserModel(
            id=user_uuid,
            email=email,
            hashed_password=get_password_hash("StrongPass!123", rounds=4),
            full_name="Execution Trader",
            is_active=True,
            role=UserRole.TRADER,
            investor_profile="MODERATE",
        )
        session.add(user)
        await session.commit()
    token = create_access_token(user_uuid, UserRole.TRADER, email=email)
    return str(user_uuid), {"Authorization": f"Bearer {token}"}


async def _portfolio_state(
    session_factory: async_sessionmaker[AsyncSession], portfolio_id: str
) -> tuple[Decimal, Decimal, dict[str, Decimal]]:
    async with session_factory() as session:
        port = await session.get(PortfolioModel, portfolio_id)
        assert port is not None
        holdings = (
            (
                await session.execute(
                    select(HoldingModel).where(HoldingModel.portfolio_id == portfolio_id)
                )
            )
            .scalars()
            .all()
        )
        return (
            Decimal(str(port.cash_balance_ars)),
            Decimal(str(port.cash_balance_usd)),
            {h.asset_ticker: Decimal(str(h.quantity)) for h in holdings},
        )


def _assert_conflict(resp: httpx.Response, expected_message: str) -> None:
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["success"] is False
    assert body["error"]["code"] == "CONFLICT"
    assert body["error"]["message"] == expected_message


# ---------------------------------------------------------------------------
# Criterion 1: Client sends invented price on MARKET
# ---------------------------------------------------------------------------


async def test_criterion_1_market_order_ignores_client_price_and_settles_at_real_price(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _seed_real_price("GGAL", 6500.00)
    _, headers = await _create_trader(session_factory)

    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Criterio 1", "cash_balance_ars": "100000.00"},
    )
    assert port_res.status_code == 201
    pid = port_res.json()["id"]

    # Client tries to inject price="0.01" on MARKET order
    create_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
            "price": "0.01",
        },
    )
    assert create_res.status_code == 201
    order = create_res.json()
    assert order["order_type"] == "MARKET"
    assert order["limit_price"] is None
    assert Decimal(str(order["price_used"])) == Decimal("6500.00")
    assert Decimal(str(order["delta_amount"])) == Decimal("65000.00")

    exec_res = await async_client.post(f"/api/v1/orders/{order['id']}/execute", headers=headers)
    assert exec_res.status_code == 200
    executed = exec_res.json()
    assert executed["status"] == "EXECUTED"
    assert Decimal(str(executed["price_used"])) == Decimal("6500.00")
    assert Decimal(str(executed["delta_amount"])) == Decimal("65000.00")

    cash_ars, _, holdings = await _portfolio_state(session_factory, pid)
    # gross=65000.00, broker=325.00, vat=68.25, market=65.00 -> net=65458.25 -> cash=34541.75
    assert cash_ars == Decimal("34541.75")
    assert holdings == {"GGAL": Decimal("10")}


async def test_market_order_without_price_reprices_at_execution_and_checks_cash(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _seed_real_price("GGAL", 5000.00)
    _, headers = await _create_trader(session_factory)

    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Reprice", "cash_balance_ars": "60000.00"},
    )
    pid = port_res.json()["id"]

    # price omitted (None) is valid for MARKET
    create_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        },
    )
    assert create_res.status_code == 201
    oid = create_res.json()["id"]

    # Price surges to 7000 before execution -> exceeds 60000 cash -> 409 without mutation
    _seed_real_price("GGAL", 7000.00)
    too_expensive = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    assert too_expensive.status_code == 409
    cash_ars, _, holdings = await _portfolio_state(session_factory, pid)
    assert cash_ars == Decimal("60000.00")
    assert holdings == {}

    # Price moves to 5200 -> settles at 5200 (not 5000) and updates price_used & delta_amount
    _seed_real_price("GGAL", 5200.00)
    ok_res = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert Decimal(str(body["price_used"])) == Decimal("5200.00")
    assert Decimal(str(body["delta_amount"])) == Decimal("52000.00")


# ---------------------------------------------------------------------------
# Criterion 2: 100% bonds without real source
# ---------------------------------------------------------------------------


async def test_criterion_2_bonds_without_real_price_rejected(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Bonos 100%", "cash_balance_ars": "200000.00"},
    )
    pid = port_res.json()["id"]

    # 1. MARKET AL30 -> 409
    market_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "AL30",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 100,
            "price": "838.70",
        },
    )
    _assert_conflict(
        market_res,
        "No hay cotización real disponible para 'AL30'. La operación requiere un precio de mercado verificado.",
    )

    # 2. LIMIT without price -> 422
    limit_no_px = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "AL30",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100,
        },
    )
    assert limit_no_px.status_code == 422

    # 3. LIMIT AL30 -> 201 CREATED, then /execute -> 409 without touching cash/holdings/status
    limit_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "AL30",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100,
            "price": "83870.00",
        },
    )
    assert limit_res.status_code == 201
    limit_order = limit_res.json()
    assert limit_order["order_type"] == "LIMIT"
    assert Decimal(str(limit_order["limit_price"])) == Decimal("83870.00")
    assert limit_order["status"] == "CREATED"

    exec_limit = await async_client.post(
        f"/api/v1/orders/{limit_order['id']}/execute", headers=headers
    )
    _assert_conflict(
        exec_limit,
        "No hay cotización real disponible para 'AL30'. La operación requiere un precio de mercado verificado.",
    )
    cash_ars, _, holdings = await _portfolio_state(session_factory, pid)
    assert cash_ars == Decimal("200000.00")
    assert holdings == {}
    get_ord = await async_client.get(f"/api/v1/orders/{limit_order['id']}", headers=headers)
    assert get_ord.json()["status"] == "CREATED"

    # 4. Direct PENDING AL30 inserted in DB -> /execute -> 409
    pending_id = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            RebalanceOrderModel(
                id=pending_id,
                portfolio_id=pid,
                ticker="AL30",
                side="BUY",
                currency="ARS",
                order_type="MARKET",
                limit_price=None,
                current_weight=Decimal("0"),
                target_weight=Decimal("50"),
                delta_amount=Decimal("83870.00"),
                estimated_shares=100,
                price_used=Decimal("83870.00"),
                status="PENDING",
                justification="Direct DB seed",
            )
        )
        await session.commit()

    exec_pending = await async_client.post(f"/api/v1/orders/{pending_id}/execute", headers=headers)
    _assert_conflict(
        exec_pending,
        "No hay cotización real disponible para 'AL30'. La operación requiere un precio de mercado verificado.",
    )


# ---------------------------------------------------------------------------
# Criterion 3: Mixed ARS/USD rebalance and LIMIT order crossing
# ---------------------------------------------------------------------------


async def test_criterion_3_mixed_rebalance_and_limit_execution(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_live_fx(monkeypatch, 1750.00)
    _seed_real_price("GGAL", 6000.00)
    _, headers = await _create_trader(session_factory)

    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Mixta C3",
            "cash_balance_ars": "200000.00",
            "cash_balance_usd": "1000.00",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "6000.00",
                    "current_price": "6000.00",
                    "currency": "ARS",
                },
                {
                    "ticker": "AL30D",
                    "quantity": "1000",
                    "average_buy_price": "65.00",
                    "current_price": "68.45",
                    "currency": "USD",
                },
            ],
        },
    )
    assert port_res.status_code == 201
    pid = port_res.json()["id"]

    # dry_run=false rejects custom_prices and fx_ccl with 422
    rej_custom = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=false",
        headers=headers,
        json={
            "targets": [{"ticker": "GGAL", "target_weight": 50.0, "tolerance_band": 1.0}],
            "custom_prices": {"GGAL": "5000.00"},
        },
    )
    assert rej_custom.status_code == 422

    rej_fx = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=false",
        headers=headers,
        json={
            "targets": [{"ticker": "GGAL", "target_weight": 50.0, "tolerance_band": 1.0}],
            "fx_ccl": "1750.00",
        },
    )
    assert rej_fx.status_code == 422

    # dry_run=true with custom_prices returns is_executable=False on custom-priced line
    sim_custom = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true",
        headers=headers,
        json={
            "targets": [{"ticker": "GGAL", "target_weight": 50.0, "tolerance_band": 1.0}],
            "custom_prices": {"GGAL": "6000.00"},
        },
    )
    assert sim_custom.status_code == 200
    assert sim_custom.json()["orders"][0]["is_executable"] is False

    # dry_run=false: AL30D diagnostic only (not persisted), GGAL sized at real price & persisted as MARKET
    reb_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=false",
        headers=headers,
        json={
            "targets": [
                {"ticker": "GGAL", "target_weight": 20.0, "tolerance_band": 1.0},
                {"ticker": "AL30D", "target_weight": 10.0, "tolerance_band": 1.0},
            ],
        },
    )
    assert reb_res.status_code == 200
    plan = reb_res.json()
    by_ticker = {o["ticker"]: o for o in plan["orders"]}

    assert by_ticker["AL30D"]["is_executable"] is False
    assert by_ticker["AL30D"]["estimated_shares"] == 0
    assert Decimal(str(by_ticker["AL30D"]["price_used"])) == Decimal("0")
    assert by_ticker["AL30D"]["price_freshness"] == "STALE"
    assert by_ticker["AL30D"]["currency"] == "USD"
    assert by_ticker["AL30D"]["price_unit"] == 100

    assert by_ticker["GGAL"]["is_executable"] is True
    assert by_ticker["GGAL"]["price_freshness"] == "LIVE"
    assert by_ticker["GGAL"]["currency"] == "ARS"
    assert by_ticker["GGAL"]["price_unit"] == 1
    assert Decimal(str(by_ticker["GGAL"]["price_used"])) == Decimal("6000.00")
    assert by_ticker["GGAL"]["estimated_shares"] > 0

    async with session_factory() as session:
        persisted = (
            (
                await session.execute(
                    select(RebalanceOrderModel).where(RebalanceOrderModel.portfolio_id == pid)
                )
            )
            .scalars()
            .all()
        )
    assert [o.ticker for o in persisted] == ["GGAL"]
    assert persisted[0].order_type == "MARKET"

    # BUY LIMIT 10 GGAL @ 5800.00 vs real 6000.00 -> 409 without touching cash/holdings
    lim_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": "5800.00",
        },
    )
    assert lim_res.status_code == 201
    lim_id = lim_res.json()["id"]

    fail_exec = await async_client.post(f"/api/v1/orders/{lim_id}/execute", headers=headers)
    _assert_conflict(
        fail_exec,
        "El precio de mercado actual de 'GGAL' (6000.00) no alcanza el límite de la orden (BUY @ 5800.00).",
    )
    cash_ars_before, _, holdings_before = await _portfolio_state(session_factory, pid)
    assert cash_ars_before == Decimal("200000.00")
    assert holdings_before["GGAL"] == Decimal("10")

    # Drop real_price to 5750.00 -> settles at 5750.00 (net ARS 57905.38), preserves limit_price
    _seed_real_price("GGAL", 5750.00)
    ok_exec = await async_client.post(f"/api/v1/orders/{lim_id}/execute", headers=headers)
    assert ok_exec.status_code == 200
    filled = ok_exec.json()
    assert filled["status"] == "EXECUTED"
    assert Decimal(str(filled["price_used"])) == Decimal("5750.00")
    assert Decimal(str(filled["limit_price"])) == Decimal("5800.00")
    assert Decimal(str(filled["delta_amount"])) == Decimal("57500.00")

    cash_ars_after, _, holdings_after = await _portfolio_state(session_factory, pid)
    assert cash_ars_after == Decimal("200000.00") - Decimal("57905.38")
    assert holdings_after["GGAL"] == Decimal("20")


async def test_rebalance_preserves_409_when_real_ccl_missing_for_cross_currency_target(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _seed_real_price("GGAL", 6000.00)
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Solo ARS", "cash_balance_ars": "100000.00"},
    )
    pid = port_res.json()["id"]

    # Target AL30D settles in USD while portfolio is pure ARS and _FX_LAST_UPDATE_AT is None -> 409
    res = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance",
        headers=headers,
        json={"targets": [{"ticker": "AL30D", "target_weight": 50.0, "tolerance_band": 1.0}]},
    )
    assert res.status_code == 409


# ---------------------------------------------------------------------------
# Criterion 4: Closed market, pre-open/None market_time, holiday, live-quotes
# ---------------------------------------------------------------------------


async def test_criterion_4_closed_market_session_open_market_time_and_holiday(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Sesion C4", "cash_balance_ars": "100000.00"},
    )
    pid = port_res.json()["id"]

    # 1. Evening 22:00 ART with observed_at 120s ago: create MARKET -> 201, execute -> 409
    evening_utc = datetime(2026, 12, 22, 22, 0, 0, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: evening_utc))
    _seed_real_price(
        "GGAL",
        6500.00,
        observed_at=evening_utc - timedelta(seconds=120),
        market_time=datetime(2026, 12, 22, 17, 59, 0, tzinfo=ART_TZ).astimezone(UTC),
    )

    create_closed = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10,
        },
    )
    assert create_closed.status_code == 201
    oid = create_closed.json()["id"]

    exec_closed = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        exec_closed,
        "Mercado cerrado para 'GGAL'. La orden queda pendiente y puede ejecutarse cuando abra la rueda.",
    )
    cash_ars, _, _ = await _portfolio_state(session_factory, pid)
    assert cash_ars == Decimal("100000.00")

    # 2. Holiday at 12:00 ART -> 409 closed
    holiday_utc = datetime(2026, 12, 25, 12, 0, 0, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: holiday_utc))
    _seed_real_price(
        "GGAL",
        6500.00,
        observed_at=holiday_utc - timedelta(seconds=10),
        market_time=holiday_utc - timedelta(seconds=15),
    )
    exec_holiday = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        exec_holiday,
        "Mercado cerrado para 'GGAL'. La orden queda pendiente y puede ejecutarse cuando abra la rueda.",
    )

    # 3. Business day 10:31 ART, observed_at 10:30:15
    open_1031 = datetime(2026, 12, 22, 10, 31, 0, tzinfo=ART_TZ).astimezone(UTC)
    obs_103015 = datetime(2026, 12, 22, 10, 30, 15, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: open_1031))

    # 3a. Previous session market_time 17:59 -> 409 (distinct message, not STALE)
    _seed_real_price(
        "GGAL",
        6500.00,
        observed_at=obs_103015,
        market_time=datetime(2026, 12, 21, 17, 59, 0, tzinfo=ART_TZ).astimezone(UTC),
    )
    exec_prev = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        exec_prev,
        "Todavía no hay un precio de esta rueda para 'GGAL'. La orden queda pendiente; reintente más tarde.",
    )

    # 3b. Google fallback market_time=None -> 409 (same distinct message)
    _seed_real_price(
        "GGAL",
        6500.00,
        observed_at=obs_103015,
        market_time=None,
        source="GOOGLE_BCBA_LIVE",
    )
    exec_none = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        exec_none,
        "Todavía no hay un precio de esta rueda para 'GGAL'. La orden queda pendiente; reintente más tarde.",
    )

    # 3c. Current session market_time 10:30:05 -> executes!
    _seed_real_price(
        "GGAL",
        6500.00,
        observed_at=obs_103015,
        market_time=datetime(2026, 12, 22, 10, 30, 5, tzinfo=ART_TZ).astimezone(UTC),
    )
    exec_ok = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    assert exec_ok.status_code == 200
    assert exec_ok.json()["status"] == "EXECUTED"


async def test_live_quotes_exposes_price_unit_market_open_and_price_in_session(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_download(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(PublicMarket10YProvider, "_download_quotes_if_due", _no_download)
    _seed_real_price("GGAL", 6500.00, observed_at=OPEN_UTC, market_time=OPEN_UTC)

    res = await async_client.get("/api/v1/market/live-quotes")
    assert res.status_code == 200
    quotes = {q["ticker"]: q for q in res.json()["data"]["quotes"]}
    assert quotes["GGAL"]["price_unit"] == 1
    assert quotes["GGAL"]["market_open"] is True
    assert quotes["GGAL"]["price_in_session"] is True
    assert quotes["GGAL"]["asset_type"] == "STOCK"

    assert quotes["AL30"]["price_unit"] == 100
    assert quotes["AL30"]["market_open"] is True
    assert quotes["AL30"]["price_in_session"] is False
    assert quotes["AL30"]["asset_type"] == "BOND"


# ---------------------------------------------------------------------------
# Rejection priority order (all 6 rejections + status first)
# ---------------------------------------------------------------------------


async def test_rejection_priority_order_and_zero_mutation(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Exact priority:
    0. Order status (already executed / terminal) without checking price
    1. No real price
    2. Scale warning
    3. Closed market
    4. STALE (open session)
    5. No price in current session (market_time < open or None)
    6. Limit not reached
    """
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Prioridad", "cash_balance_ars": "500000.00"},
    )
    pid = port_res.json()["id"]

    # Insert TX26 holding with price_scale_unverified=True
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker="TX26",
                name="Boncer 2026",
                asset_type="BOND_SOVEREIGN",
                currency="ARS",
                sector="GOVERNMENT",
                market="BYMA",
                price_unit=100,
            )
        )
        await session.flush()
        session.add(
            HoldingModel(
                portfolio_id=pid,
                asset_ticker="TX26",
                quantity=Decimal("100"),
                average_buy_price=Decimal("1200.00"),
                current_price=Decimal("1200.00"),
                price_scale_unverified=True,
            )
        )
        await session.commit()

    # Create BUY LIMIT TX26 @ 1000 (lower than any real price we'll seed -> fails limit too)
    ord_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "TX26",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100,
            "price": "1000.00",
        },
    )
    assert ord_res.status_code == 201
    oid = ord_res.json()["id"]

    # Also test terminal order status beats missing real price
    cancel_ord = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "TX26",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100,
            "price": "1000.00",
        },
    )
    cancel_id = cancel_ord.json()["id"]
    await async_client.post(f"/api/v1/orders/{cancel_id}/cancel", headers=headers)
    term_res = await async_client.post(f"/api/v1/orders/{cancel_id}/execute", headers=headers)
    assert term_res.status_code == 400

    # Set closed market + no real price + scale_warning + uncrossed limit -> Priority 1 (no real price)
    evening_utc = datetime(2026, 12, 22, 22, 0, 0, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: evening_utc))
    r1 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r1,
        "No hay cotización real disponible para 'TX26'. La operación requiere un precio de mercado verificado.",
    )

    # Add STALE real price without market_time while market closed + scale_warning -> Priority 2 (scale_warning)
    _seed_real_price(
        "TX26",
        1500.00,
        observed_at=evening_utc - timedelta(seconds=900),
        market_time=None,
    )
    r2 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r2,
        "La posición de 'TX26' tiene un precio de escala dudosa. Corríjalo antes de operar.",
    )

    # Clear scale_warning -> still closed + STALE + no market_time + limit fail -> Priority 3 (closed market)
    async with session_factory() as session:
        h = (
            await session.execute(
                select(HoldingModel).where(
                    HoldingModel.portfolio_id == pid, HoldingModel.asset_ticker == "TX26"
                )
            )
        ).scalar_one()
        h.price_scale_unverified = False
        await session.commit()

    r3 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r3,
        "Mercado cerrado para 'TX26'. La orden queda pendiente y puede ejecutarse cuando abra la rueda.",
    )

    # Open market (14:00 ART), STALE (900s > 600s) + no market_time + limit fail -> Priority 4 (STALE)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: OPEN_UTC))
    _seed_real_price(
        "TX26",
        1500.00,
        observed_at=OPEN_UTC - timedelta(seconds=900),
        market_time=None,
    )
    r4 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r4,
        "Cotización real desactualizada para 'TX26' (900 s > 600 s). Reintente cuando se restablezca el proveedor.",
    )

    # Fresh observed_at, market_time=None + limit fail -> Priority 5 (sin precio de esta rueda)
    _seed_real_price(
        "TX26", 1500.00, observed_at=OPEN_UTC - timedelta(seconds=10), market_time=None
    )
    r5 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r5,
        "Todavía no hay un precio de esta rueda para 'TX26'. La orden queda pendiente; reintente más tarde.",
    )

    # In-session market_time + limit fail -> Priority 6 (límite no alcanzado)
    _seed_real_price("TX26", 1500.00, observed_at=OPEN_UTC, market_time=OPEN_UTC)
    r6 = await async_client.post(f"/api/v1/orders/{oid}/execute", headers=headers)
    _assert_conflict(
        r6,
        "El precio de mercado actual de 'TX26' (1500.00) no alcanza el límite de la orden (BUY @ 1000.00).",
    )

    # Verify zero mutation after all 6 rejections
    cash_ars, _, holdings = await _portfolio_state(session_factory, pid)
    assert cash_ars == Decimal("500000.00")
    assert holdings == {"TX26": Decimal("100")}


# ---------------------------------------------------------------------------
# Removal of cash_balance_* from PATCH and PUT /portfolios/{id}
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["patch", "put"])
@pytest.mark.parametrize("field", ["cash_balance_ars", "cash_balance_usd"])
async def test_portfolio_patch_and_put_reject_cash_balances_422(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    method: str,
    field: str,
) -> None:
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Caja Protegida",
            "cash_balance_ars": "50000.00",
            "cash_balance_usd": "100.00",
        },
    )
    pid = port_res.json()["id"]

    res = await getattr(async_client, method)(
        f"/api/v1/portfolios/{pid}",
        headers=headers,
        json={"name": "Intento", field: "999999.00"},
    )
    assert res.status_code == 422
    cash_ars, cash_usd, _ = await _portfolio_state(session_factory, pid)
    assert cash_ars == Decimal("50000.00")
    assert cash_usd == Decimal("100.00")


# ---------------------------------------------------------------------------
# Follower sync_shared_state_if_stale on /execute and PATCH -> FILLED
# ---------------------------------------------------------------------------


async def test_execute_and_patch_filled_sync_shared_state_from_follower(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, headers = await _create_trader(session_factory)
    port_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Follower", "cash_balance_ars": "200000.00"},
    )
    pid = port_res.json()["id"]

    # Create a LIMIT order before follower has any local L1 price
    ord_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 5,
            "price": "7000.00",
        },
    )
    oid = ord_res.json()["id"]

    # Advance FSM to SUBMITTED so we can test PATCH -> FILLED
    assert (
        await async_client.patch(
            f"/api/v1/orders/{oid}", headers=headers, json={"new_state": "VALIDATED"}
        )
    ).status_code == 200
    assert (
        await async_client.patch(
            f"/api/v1/orders/{oid}", headers=headers, json={"new_state": "SUBMITTED"}
        )
    ).status_code == 200

    snap = MarketSnapshot(
        generated_at=OPEN_UTC,
        last_external_sync_at=OPEN_UTC,
        real_prices={
            "GGAL": {
                "price": 6200.0,
                "previous_close": 6100.0,
                "source": "YAHOO_LIVE",
                "observed_at": OPEN_UTC.isoformat(),
                "market_time": OPEN_UTC.isoformat(),
            }
        },
        quotes={},
        session_open={},
        fx=(1750.0, 1700.0),
        fx_last_update_at=OPEN_UTC,
        last_real_update_at=OPEN_UTC,
    )

    class _FakeSharedStore:
        shared = True

        async def load_snapshot(self) -> MarketSnapshot | None:
            return snap

        async def is_bars_failed(self, ticker: str, timeframe: str) -> bool:
            return False

        async def mark_bars_failed(self, ticker: str, timeframe: str, ttl_seconds: float) -> None:
            return None

    PublicMarket10YProvider.configure_shared_state(_FakeSharedStore(), None)  # type: ignore[arg-type]

    fill_res = await async_client.patch(
        f"/api/v1/orders/{oid}", headers=headers, json={"new_state": "FILLED"}
    )
    assert fill_res.status_code == 200
    assert fill_res.json()["status"] == "FILLED"
    assert Decimal(str(fill_res.json()["price_used"])) == Decimal("6200.00")


async def test_peso_quote_never_prices_an_asset_stored_in_dollars(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AAPL quotes in ARS on BYMA; a position loaded in USD must not read ARS 21000 as USD."""
    _seed_live_fx(monkeypatch, 1750.0)
    _seed_real_price("AAPL", 21000.0)
    _, headers = await _create_trader(session_factory)
    created = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "CEDEAR en dólares",
            "cash_balance_ars": "0",
            "cash_balance_usd": "1000000",
            "holdings": [
                {
                    "ticker": "AAPL",
                    "quantity": "10",
                    "average_buy_price": "12",
                    "current_price": "12",
                    "currency": "USD",
                }
            ],
        },
    )
    assert created.status_code == 201
    pid = created.json()["id"]
    holding = created.json()["holdings"][0]
    assert Decimal(str(holding["market_value_native"])) == Decimal("120.00")
    assert holding["price_is_real"] is False

    async with session_factory() as session:
        await MarketPriceSync.persist_in_session(session, PublicMarket10YProvider._REAL_PRICES)
    async with session_factory() as session:
        stored = await session.scalar(
            select(HoldingModel.current_price).where(HoldingModel.portfolio_id == pid)
        )
    assert stored == Decimal("12")

    message = (
        "No hay cotización real disponible para 'AAPL'. "
        "La operación requiere un precio de mercado verificado."
    )
    body = {"portfolio_id": pid, "ticker": "AAPL", "side": "BUY", "quantity": 1}
    _assert_conflict(await async_client.post("/api/v1/orders", headers=headers, json=body), message)
    limit = await async_client.post(
        "/api/v1/orders", headers=headers, json={**body, "order_type": "LIMIT", "price": "99999"}
    )
    assert limit.status_code == 201
    _assert_conflict(
        await async_client.post(f"/api/v1/orders/{limit.json()['id']}/execute", headers=headers),
        message,
    )

    plan = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true",
        headers=headers,
        json={"targets": [{"ticker": "AAPL", "target_weight": "50"}]},
    )
    assert plan.status_code == 200
    assert plan.json()["orders"][0]["is_executable"] is False


@pytest.mark.parametrize("held", [True, False])
async def test_order_is_not_settled_after_its_asset_changed_currency(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    held: bool,
) -> None:
    """A peso order must not average ARS prices into a position now kept in dollars."""
    _seed_real_price("AAPL", 21000.0)
    _, headers = await _create_trader(session_factory)
    position = {
        "ticker": "AAPL",
        "quantity": "10",
        "average_buy_price": "20000",
        "current_price": "20000",
        "currency": "ARS",
    }
    created = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Cambio de moneda",
            "cash_balance_ars": "1000000",
            "cash_balance_usd": "0",
            "holdings": [position],
        },
    )
    assert created.status_code == 201
    pid = created.json()["id"]
    order = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={"portfolio_id": pid, "ticker": "AAPL", "side": "BUY", "quantity": 1},
    )
    assert order.status_code == 201

    async with session_factory() as session:
        asset = await session.get(AssetModel, "AAPL")
        assert asset is not None
        asset.currency = "USD"
        if not held:
            holding = await session.scalar(
                select(HoldingModel).where(HoldingModel.portfolio_id == pid)
            )
            await session.delete(holding)
        await session.commit()

    before = await _portfolio_state(session_factory, pid)
    _assert_conflict(
        await async_client.post(f"/api/v1/orders/{order.json()['id']}/execute", headers=headers),
        "La moneda de 'AAPL' cambió después de crear la orden (ARS). "
        "Cancele la orden y vuelva a cargarla.",
    )
    assert await _portfolio_state(session_factory, pid) == before
