"""
Integration tests for L-01 monetary precision, order settlement, currency resolution,
SNAPSHOT ingestion preservation, MarketPriceSync, PostgreSQL Numeric(20, 8) roundtrip,
and REST decimal string serialization (T-1.1.2 RED -> T-1.1.3 GREEN).

Uses the shared database harness from tests/conftest.py (PostgreSQL when TEST_DATABASE_URL
is set, otherwise SQLite in-memory; ADR-0007).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from app.services.market_price_sync import MarketPriceSync
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]

_OPEN_SESSION_UTC = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)  # 14:00 ART (BYMA open)


def _seed_market_quotes(
    monkeypatch: pytest.MonkeyPatch,
    prices: dict[str, float],
    *,
    fx_ccl: float | None = None,
) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: _OPEN_SESSION_UTC))
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            t.upper(): {
                "price": px,
                "previous_close": px,
                "source": "YAHOO_LIVE",
                "observed_at": _OPEN_SESSION_UTC.isoformat(),
                "market_time": _OPEN_SESSION_UTC.isoformat(),
            }
            for t, px in prices.items()
        },
    )
    if fx_ccl is not None:
        monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (fx_ccl, fx_ccl - 50.0))
        monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", _OPEN_SESSION_UTC)


async def _seed_trader_and_portfolio(
    session_factory: SessionFactory,
    *,
    cash_ars: Decimal = Decimal("10000.00"),
    cash_usd: Decimal = Decimal("5000.00"),
    assets: list[AssetModel] | None = None,
    holdings: list[tuple[str, Decimal, Decimal, Decimal]] | None = None,
) -> tuple[str, dict[str, str]]:
    """Seed a TRADER user, portfolio, optional assets and holdings; return (portfolio_id, headers)."""
    user = UserModel(
        id=uuid.uuid4(),
        email=f"l01_{uuid.uuid4().hex[:10]}@investai.internal",
        hashed_password=get_password_hash("PrecisionPass!2026", rounds=4),
        full_name="L01 Precision Trader",
        role=UserRole.TRADER,
        is_active=True,
    )
    portfolio_id = str(uuid.uuid4())
    portfolio = PortfolioModel(
        id=portfolio_id,
        user_id=str(user.id),
        name="Cartera L01 Precision",
        investor_profile="MODERATE",
        cash_balance_ars=cash_ars,
        cash_balance_usd=cash_usd,
    )
    async with session_factory() as session:
        session.add(user)
        for asset in assets or []:
            session.add(asset)
        await session.flush()
        session.add(portfolio)
        await session.flush()
        for ticker, qty, avg_px, cur_px in holdings or []:
            session.add(
                HoldingModel(
                    portfolio_id=portfolio_id,
                    asset_ticker=ticker,
                    quantity=qty,
                    average_buy_price=avg_px,
                    current_price=cur_px,
                )
            )
        await session.commit()

    token = create_access_token(user.id, user.role, email=user.email)
    return portfolio_id, {"Authorization": f"Bearer {token}"}


async def test_buy_3_at_1234_57_exact_byma_settlement(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Buy 3 @ 1234.57 ARS -> cash = 10000.00 - (3703.71 + 18.52 + 3.89 + 3.70) = 6270.18 exact."""
    _seed_market_quotes(monkeypatch, {"GGAL": 1234.57})
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("10000.00"),
        assets=[AssetModel(ticker="GGAL", name="Galicia", asset_type="STOCK", currency="ARS")],
    )
    create_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 3,
            "price": "1234.57",
            "currency": "ARS",
        },
    )
    assert create_res.status_code == 201
    order_id = create_res.json()["id"]

    exec_res = await async_client.post(f"/api/v1/orders/{order_id}/execute", headers=headers)
    assert exec_res.status_code == 200

    port_res = await async_client.get(f"/api/v1/portfolios/{portfolio_id}", headers=headers)
    assert port_res.status_code == 200
    body = port_res.json()
    assert isinstance(body["cash_balance_ars"], str)
    assert Decimal(body["cash_balance_ars"]) == Decimal("6270.18")

    # Also test HALF_UP on 1 @ 5.00 ARS: broker_fee = 0.025 -> 0.03 (not 0.02)
    _seed_market_quotes(monkeypatch, {"GGAL": 5.00})
    create_hu = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 1,
            "price": "5.00",
            "currency": "ARS",
        },
    )
    assert create_hu.status_code == 201
    exec_hu = await async_client.post(
        f"/api/v1/orders/{create_hu.json()['id']}/execute", headers=headers
    )
    assert exec_hu.status_code == 200

    port_res2 = await async_client.get(f"/api/v1/portfolios/{portfolio_id}", headers=headers)
    assert Decimal(port_res2.json()["cash_balance_ars"]) == Decimal("6265.13")


async def test_underfunded_buy_and_invalid_sells_return_409_without_mutation(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Underfunded buy, unheld sell, and oversized sell return 409 and leave state untouched."""
    _seed_market_quotes(monkeypatch, {"GGAL": 100.00, "YPFD": 500.00})
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("1000.00"),
        assets=[
            AssetModel(ticker="GGAL", name="Galicia", asset_type="STOCK", currency="ARS"),
            AssetModel(ticker="YPFD", name="YPF", asset_type="STOCK", currency="ARS"),
        ],
        holdings=[("GGAL", Decimal("5"), Decimal("100.00"), Decimal("100.00"))],
    )

    # 1. Underfunded buy: gross 1000 + fees 7.05 > 1000.00
    buy_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": "100.00",
        },
    )
    assert buy_res.status_code == 201
    buy_id = buy_res.json()["id"]
    exec_buy = await async_client.post(f"/api/v1/orders/{buy_id}/execute", headers=headers)
    assert exec_buy.status_code == 409

    # 2. Sell with no holding (YPFD)
    sell_unheld = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "YPFD",
            "side": "SELL",
            "order_type": "LIMIT",
            "quantity": 1,
            "price": "500.00",
        },
    )
    assert sell_unheld.status_code == 201
    exec_unheld = await async_client.post(
        f"/api/v1/orders/{sell_unheld.json()['id']}/execute", headers=headers
    )
    assert exec_unheld.status_code == 409

    # 3. Oversized sell (6 > 5 GGAL)
    sell_over = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "SELL",
            "order_type": "LIMIT",
            "quantity": 6,
            "price": "100.00",
        },
    )
    assert sell_over.status_code == 201
    exec_over = await async_client.post(
        f"/api/v1/orders/{sell_over.json()['id']}/execute", headers=headers
    )
    assert exec_over.status_code == 409

    # Verify zero side effects on cash, holding, and order statuses
    async with session_factory() as session:
        port = await session.get(PortfolioModel, portfolio_id)
        assert port is not None
        assert Decimal(str(port.cash_balance_ars)) == Decimal("1000.00")
        h = (
            await session.execute(
                select(HoldingModel).where(
                    HoldingModel.portfolio_id == portfolio_id,
                    HoldingModel.asset_ticker == "GGAL",
                )
            )
        ).scalar_one()
        assert Decimal(str(h.quantity)) == Decimal("5")
        for oid in (buy_id, sell_unheld.json()["id"], sell_over.json()["id"]):
            order_row = await session.get(RebalanceOrderModel, oid)
            assert order_row is not None
            assert order_row.status == "CREATED"


async def test_fractional_order_quantity_returns_422(
    async_client: httpx.AsyncClient, session_factory: SessionFactory
) -> None:
    """Orders accept integer quantities only: 0.4 must be rejected with 422."""
    portfolio_id, headers = await _seed_trader_and_portfolio(session_factory)
    res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 0.4,
            "price": "100.00",
        },
    )
    assert res.status_code == 422


async def test_patch_on_executed_order_returns_409_no_double_settlement(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PATCH on an EXECUTED order returns 409 and never settles a second time."""
    _seed_market_quotes(monkeypatch, {"GGAL": 1000.00})
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("50000.00"),
        assets=[AssetModel(ticker="GGAL", name="Galicia", asset_type="STOCK", currency="ARS")],
    )
    create_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": "1000.00",
        },
    )
    assert create_res.status_code == 201
    order_id = create_res.json()["id"]

    exec_res = await async_client.post(f"/api/v1/orders/{order_id}/execute", headers=headers)
    assert exec_res.status_code == 200

    cash_after_first = Decimal(
        str(
            (await async_client.get(f"/api/v1/portfolios/{portfolio_id}", headers=headers)).json()[
                "cash_balance_ars"
            ]
        )
    )

    patch_res = await async_client.patch(
        f"/api/v1/orders/{order_id}",
        headers=headers,
        json={"new_state": "VALIDATED"},
    )
    assert patch_res.status_code == 409

    cash_after_patch = Decimal(
        str(
            (await async_client.get(f"/api/v1/portfolios/{portfolio_id}", headers=headers)).json()[
                "cash_balance_ars"
            ]
        )
    )
    assert cash_after_patch == cash_after_first


async def test_missing_price_returns_422_and_non_listed_usd_asset_debits_usd(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIMIT order without price returns 422; buy of USD asset outside USD_NATIVE_TICKERS debits USD."""
    _seed_market_quotes(monkeypatch, {"ONUSD": 100.00})
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("100000.00"),
        cash_usd=Decimal("5000.00"),
        assets=[
            AssetModel(
                ticker="ONUSD",
                name="Obligacion Negociable USD",
                asset_type="BOND",
                currency="USD",
            )
        ],
    )

    missing_px = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "ONUSD",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
        },
    )
    assert missing_px.status_code == 422

    # Client sends currency="ARS" (as the SPA does); server must resolve USD from AssetModel
    buy_usd = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": portfolio_id,
            "ticker": "ONUSD",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 10,
            "price": "100.00",
            "currency": "ARS",
        },
    )
    assert buy_usd.status_code == 201
    order_id = buy_usd.json()["id"]

    exec_usd = await async_client.post(f"/api/v1/orders/{order_id}/execute", headers=headers)
    assert exec_usd.status_code == 200

    async with session_factory() as session:
        port = await session.get(PortfolioModel, portfolio_id)
        assert port is not None
        assert Decimal(str(port.cash_balance_ars)) == Decimal("100000.00")
        assert Decimal(str(port.cash_balance_usd)) == Decimal("3992.95")


async def test_rebalance_persists_currency_usd_and_zero_price_line_rules(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebalance stores currency='USD' on executable USD assets, skips persisting non-real lines, and zero-share orders fail /execute (422) but cancel."""
    _seed_market_quotes(monkeypatch, {"AL30D": 68.00}, fx_ccl=1200.0)
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("100000.00"),
        cash_usd=Decimal("5000.00"),
        assets=[
            AssetModel(
                ticker="AL30D",
                name="Bonar 2030 USD",
                asset_type="BOND_SOVEREIGN",
                currency="USD",
                price_unit=100,
            ),
            AssetModel(ticker="NOPX", name="Sin Precio", asset_type="EQUITY", currency="ARS"),
        ],
        holdings=[
            ("AL30D", Decimal("10"), Decimal("65.00"), Decimal("68.00")),
            ("NOPX", Decimal("5"), Decimal("0.00"), Decimal("0.00")),
        ],
    )

    reb_res = await async_client.post(
        f"/api/v1/portfolios/{portfolio_id}/rebalance",
        headers=headers,
        json={
            "targets": [
                {"ticker": "AL30D", "target_weight": 50.0, "tolerance_band": 1.0},
                {"ticker": "NOPX", "target_weight": 50.0, "tolerance_band": 1.0},
            ],
        },
    )
    assert reb_res.status_code == 200
    resp_by_ticker = {o["ticker"]: o for o in reb_res.json()["orders"]}
    assert resp_by_ticker["AL30D"]["is_executable"] is True
    assert resp_by_ticker["AL30D"]["currency"] == "USD"
    assert resp_by_ticker["NOPX"]["is_executable"] is False
    assert resp_by_ticker["NOPX"]["estimated_shares"] == 0
    assert Decimal(str(resp_by_ticker["NOPX"]["price_used"])) == Decimal("0")

    async with session_factory() as session:
        orders = (
            (
                await session.execute(
                    select(RebalanceOrderModel).where(
                        RebalanceOrderModel.portfolio_id == portfolio_id
                    )
                )
            )
            .scalars()
            .all()
        )

    by_ticker = {o.ticker: o for o in orders}
    assert "AL30D" in by_ticker
    assert by_ticker["AL30D"].currency == "USD"
    assert by_ticker["AL30D"].order_type == "MARKET"
    assert "NOPX" not in by_ticker

    # A zero-share order persisted in DB with a valid real quote still fails /execute with 422 and cancels cleanly
    _seed_market_quotes(monkeypatch, {"AL30D": 68.00, "NOPX": 100.00}, fx_ccl=1200.0)
    nopx_id = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(
            RebalanceOrderModel(
                id=nopx_id,
                portfolio_id=portfolio_id,
                ticker="NOPX",
                side="BUY",
                currency="ARS",
                order_type="MARKET",
                limit_price=None,
                current_weight=Decimal("0"),
                target_weight=Decimal("50"),
                delta_amount=Decimal("0"),
                estimated_shares=0,
                price_used=Decimal("0"),
                status="PENDING",
                justification="Zero-share order",
            )
        )
        await session.commit()

    exec_nopx = await async_client.post(f"/api/v1/orders/{nopx_id}/execute", headers=headers)
    assert exec_nopx.status_code == 422

    cancel_nopx = await async_client.patch(
        f"/api/v1/orders/{nopx_id}",
        headers=headers,
        json={"new_state": "CANCELLED", "reason": "Sin cotizacion"},
    )
    assert cancel_nopx.status_code == 200
    assert cancel_nopx.json()["status"] == "CANCELLED"


async def test_snapshot_ingestion_preserves_rejected_row_and_removes_zero_qty(
    async_client: httpx.AsyncClient, session_factory: SessionFactory
) -> None:
    """In SNAPSHOT mode: rejected row preserves existing holding; zero-qty row removes it."""
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        assets=[
            AssetModel(ticker="GGAL", name="Galicia", asset_type="STOCK", currency="ARS"),
            AssetModel(ticker="YPFD", name="YPF", asset_type="STOCK", currency="ARS"),
            AssetModel(ticker="AL30", name="Bonar 30", asset_type="BOND", currency="ARS"),
        ],
        holdings=[
            ("GGAL", Decimal("100"), Decimal("4000"), Decimal("5000")),
            ("YPFD", Decimal("50"), Decimal("20000"), Decimal("25000")),
            ("AL30", Decimal("200"), Decimal("700"), Decimal("800")),
        ],
    )

    csv_content = (
        b"Ticker,Cantidad,PrecioCompra,Moneda\n"
        b"GGAL,120,4500,ARS\n"
        b"YPFD,-10,25000,ARS\n"  # rejected (negative quantity) -> must preserve YPFD!
        b"AL30,0,800,ARS\n"  # ZERO_QUANTITY -> must delete AL30!
    )

    res = await async_client.post(
        "/api/v1/ingestion/upload-report",
        headers=headers,
        data={"portfolio_id": portfolio_id, "mode": "SNAPSHOT"},
        files={"file": ("extracto.csv", csv_content, "text/csv")},
    )
    assert res.status_code == 200

    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(HoldingModel).where(HoldingModel.portfolio_id == portfolio_id)
                )
            )
            .scalars()
            .all()
        )
    tickers = {r.asset_ticker for r in rows}
    assert "GGAL" in tickers
    assert "YPFD" in tickers  # preserved despite rejection
    assert "AL30" not in tickers  # removed because ZERO_QUANTITY


async def test_market_price_sync_double_cycle_100_1_and_skips_inf_only(
    session_factory: SessionFactory,
) -> None:
    """Double sync with 100.1 writes 0 on second cycle (guard); inf ticker is skipped cleanly."""
    t_ok = f"OK{uuid.uuid4().hex[:6].upper()}"
    t_inf = f"INF{uuid.uuid4().hex[:6].upper()}"
    await _seed_trader_and_portfolio(
        session_factory,
        assets=[
            AssetModel(ticker=t_ok, name="OK Asset", asset_type="STOCK", currency="ARS"),
            AssetModel(ticker=t_inf, name="INF Asset", asset_type="STOCK", currency="ARS"),
        ],
        holdings=[
            (t_ok, Decimal("10"), Decimal("90"), Decimal("95")),
            (t_inf, Decimal("10"), Decimal("90"), Decimal("95")),
        ],
    )

    sync = MarketPriceSync(session_factory)
    prices = {
        t_ok: {
            "price": 100.1,
            "previous_close": 95.0,
            "source": "YAHOO_LIVE",
            "observed_at": _OPEN_SESSION_UTC.isoformat(),
        },
        t_inf: {
            "price": float("inf"),
            "previous_close": 95.0,
            "source": "YAHOO_LIVE",
            "observed_at": _OPEN_SESSION_UTC.isoformat(),
        },
    }
    written_1 = await sync.persist(prices)
    assert written_1 == 1

    written_2 = await sync.persist(prices)
    assert written_2 == 0

    async with session_factory() as session:
        h_ok = (
            await session.execute(select(HoldingModel).where(HoldingModel.asset_ticker == t_ok))
        ).scalar_one()
        h_inf = (
            await session.execute(select(HoldingModel).where(HoldingModel.asset_ticker == t_inf))
        ).scalar_one()
        assert Decimal(str(h_ok.current_price)) == Decimal("100.1")
        assert Decimal(str(h_inf.current_price)) == Decimal("95")


@pytest.mark.postgres_only
async def test_postgres_numeric_20_8_preserves_18_significant_digits(
    session_factory: SessionFactory,
) -> None:
    """1234567890.12345678 loses its 8th decimal in float64; PostgreSQL Numeric(20, 8) keeps it."""
    target = Decimal("1234567890.12345678")
    portfolio_id, _ = await _seed_trader_and_portfolio(
        session_factory, cash_ars=target, cash_usd=Decimal("0")
    )

    async with session_factory() as session:
        port = await session.get(PortfolioModel, portfolio_id)
        assert port is not None
        assert isinstance(port.cash_balance_ars, Decimal)
        assert port.cash_balance_ars == target


async def test_rest_serialization_strings_for_accounting_and_numbers_for_analytics(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Accounting fields serialize as JSON strings; asset_metrics stays numeric; risk report serializes."""
    from datetime import UTC, datetime

    from app.domain.services.market_data_provider import PublicMarket10YProvider

    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (1750.0, 1700.0))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", datetime.now(UTC))
    portfolio_id, headers = await _seed_trader_and_portfolio(
        session_factory,
        cash_ars=Decimal("250000.00"),
        cash_usd=Decimal("1000.00"),
        assets=[
            AssetModel(
                ticker="GGAL",
                name="Galicia",
                asset_type="STOCK",
                currency="ARS",
                cedear_ratio=Decimal("10"),
            )
        ],
        holdings=[("GGAL", Decimal("10"), Decimal("4800.00"), Decimal("5120.00"))],
    )

    # Portfolio detail
    p_res = await async_client.get(f"/api/v1/portfolios/{portfolio_id}", headers=headers)
    assert p_res.status_code == 200
    p_data = p_res.json()
    assert isinstance(p_data["cash_balance_ars"], str)
    assert isinstance(p_data["cash_balance_usd"], str)
    assert isinstance(p_data["total_market_value_ars"], str)
    assert isinstance(p_data["total_market_value_usd"], str)
    h_data = p_data["holdings"][0]
    for field in ("quantity", "average_buy_price", "current_price", "total_cost", "market_value"):
        assert isinstance(h_data[field], str), f"Expected str for holding.{field}"
    assert isinstance(h_data["asset"]["cedear_ratio"], str)

    # Rebalance: accounting fields as str, asset_metrics numeric (guard)
    reb = await async_client.post(
        f"/api/v1/portfolios/{portfolio_id}/rebalance?dry_run=true",
        headers=headers,
        json={"targets": [{"ticker": "GGAL", "target_weight": 50.0, "tolerance_band": 1.0}]},
    )
    assert reb.status_code == 200
    reb_data = reb.json()
    assert isinstance(reb_data["available_cash"], str)
    if reb_data["asset_metrics"]:
        m0 = reb_data["asset_metrics"][0]
        assert isinstance(m0["current_weight"], int | float)
        assert isinstance(m0["volatility_annualized"], int | float)

    # Risk evaluation: report_payload serializes cleanly (guard)
    risk_res = await async_client.get(
        f"/api/v1/portfolios/{portfolio_id}/evaluate", headers=headers
    )
    assert risk_res.status_code == 200
