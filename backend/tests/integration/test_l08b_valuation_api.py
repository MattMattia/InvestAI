"""
Integration tests for L-08b T-08b.3 API contracts:
- Unified valuation across GET /portfolios, GET /portfolios/{id}, POST /portfolios,
  PATCH /portfolios/{id}, POST /cash-movements, GET /evaluate, POST /rebalance, POST /tail-risk
- 100% bonds evaluation + RULE_DATA_001 + valuation_context in snapshots
- Missing real FX behavior (FX_UNAVAILABLE on reads, 409 on evaluate/rebalance/tail-risk,
  single-currency omit fx_ccl without false CRITICAL, optimize works without FX)
- POST /holdings manual scale & clearing price_scale_unverified & 422 on unknown ticker
- BacktestResult.price_series_source
- Broker imports scale normalization & warnings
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
from app.models.risk_audit import RiskAuditSnapshotModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _isolate_market_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (1668.8, 1581.1))
    monkeypatch.setattr(PublicMarket10YProvider, "_LAST_REAL_UPDATE_AT", None)


async def _create_trader(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, dict[str, str]]:
    user_uuid = uuid.uuid4()
    email = f"l08b_{user_uuid.hex[:8]}@test.com"
    async with session_factory() as session:
        user = UserModel(
            id=user_uuid,
            email=email,
            hashed_password=get_password_hash("StrongPass!123", rounds=4),
            full_name="L08b Trader",
            is_active=True,
            role=UserRole.TRADER,
            investor_profile="MODERATE",
        )
        session.add(user)
        await session.commit()
    token = create_access_token(user_uuid, UserRole.TRADER, email=email)
    return str(user_uuid), {"Authorization": f"Bearer {token}"}


def _seed_live_fx(monkeypatch: pytest.MonkeyPatch, ccl: float = 1750.0) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (ccl, ccl - 50.0))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", now)


async def test_api_criterion_1_mixed_portfolio_parity_across_list_and_detail(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_live_fx(monkeypatch, 1750.0)
    now_iso = datetime.now(UTC).isoformat()
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            "GGAL": {
                "price": 6500.0,
                "previous_close": 6400.0,
                "source": "YAHOO",
                "observed_at": now_iso,
            }
        },
    )
    _, headers = await _create_trader(session_factory)

    create_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Cartera Criterio 1",
            "investor_profile": "MODERATE",
            "cash_balance_ars": "100000.00",
            "cash_balance_usd": "200.00",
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
    assert create_res.status_code == 201
    created = create_res.json()
    pid = created["id"]

    assert Decimal(str(created["total_market_value_ars"])) == Decimal("1712875.00")
    assert Decimal(str(created["total_market_value_usd"])) == Decimal("978.79")
    assert Decimal(str(created["total_cost_ars"])) == Decimal("1197500.00")
    assert Decimal(str(created["unrealized_pnl_ars"])) == Decimal("65375.00")
    assert Decimal(str(created["unrealized_pnl_pct"])) == Decimal("5.46")
    assert created["stale_tickers"] == ["AL30D"]
    assert created["valuation_status"] == "PARTIAL_STALE"

    list_res = await async_client.get("/api/v1/portfolios", headers=headers)
    assert list_res.status_code == 200
    card = next(item for item in list_res.json() if item["id"] == pid)
    detail = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()

    assert card["total_market_value_ars"] == detail["total_market_value_ars"]
    assert card["total_market_value_usd"] == detail["total_market_value_usd"]
    assert card["valuation_status"] == detail["valuation_status"] == "PARTIAL_STALE"
    assert card["stale_tickers"] == detail["stale_tickers"] == ["AL30D"]

    # Tail-risk uses unified valuation and reports fx_ccl_used and stale_tickers
    tail_res = await async_client.post(f"/api/v1/portfolios/{pid}/tail-risk", headers=headers)
    assert tail_res.status_code == 200
    tail_data = tail_res.json()
    assert Decimal(str(tail_data["fx_ccl_used"])) == Decimal("1750.00")
    assert tail_data["stale_tickers"] == ["AL30D"]


async def test_api_criterion_2_100pct_bonds_evaluate_and_snapshot_context(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_live_fx(monkeypatch, 1750.0)
    _, headers = await _create_trader(session_factory)

    create_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Cartera 100% Bonos",
            "investor_profile": "MODERATE",
            "cash_balance_ars": "0",
            "cash_balance_usd": "0",
            "holdings": [
                {
                    "ticker": "AL30",
                    "quantity": "5000",
                    "average_buy_price": "80000.00",
                    "current_price": "83870.00",
                    "currency": "ARS",
                },
                {
                    "ticker": "GD30D",
                    "quantity": "2000",
                    "average_buy_price": "68.00",
                    "current_price": "70.10",
                    "currency": "USD",
                },
            ],
        },
    )
    assert create_res.status_code == 201
    pid = create_res.json()["id"]

    eval_res = await async_client.get(f"/api/v1/portfolios/{pid}/evaluate", headers=headers)
    assert eval_res.status_code == 200
    data = eval_res.json()
    assert data["compliance_status"] == "NON_COMPLIANT"

    fi_rule = next(r for r in data["results"] if r["rule_id"] == "RULE_FI_001")
    assert fi_rule["passed"] is True
    assert fi_rule["details"]["current_fixed_income_pct"] == 100.0

    sec_rule = next(r for r in data["results"] if r["rule_id"] == "RULE_CONC_002")
    assert sec_rule["details"]["sector"] == "GOVERNMENT"
    assert sec_rule["details"]["current_weight_pct"] == 100.0

    data_rule = next(r for r in data["results"] if r["rule_id"] == "RULE_DATA_001")
    assert data_rule["passed"] is False
    assert data_rule["severity"] == "WARNING"
    assert data_rule["details"]["stale_tickers"] == ["AL30", "GD30D"]

    async with session_factory() as session:
        snap = await session.get(RiskAuditSnapshotModel, data["snapshot_id"])
        assert snap is not None
        vc = snap.report_payload["valuation_context"]
        assert vc["fx_ccl_used"] == 1750.0
        assert vc["fx_data_freshness"] == "LIVE"
        assert vc["stale_tickers"] == ["AL30", "GD30D"]


async def test_api_criterion_3_no_fx_behavior_across_endpoints(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_iso = datetime.now(UTC).isoformat()
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            "GGAL": {
                "price": 6500.0,
                "previous_close": 6400.0,
                "source": "YAHOO",
                "observed_at": now_iso,
            }
        },
    )
    _, headers = await _create_trader(session_factory)

    # Mixed portfolio without real FX
    create_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Mixta Sin FX",
            "cash_balance_ars": "100000.00",
            "cash_balance_usd": "200.00",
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
    assert create_res.status_code == 201
    mixed = create_res.json()
    pid = mixed["id"]
    assert mixed["valuation_status"] == "FX_UNAVAILABLE"
    assert mixed["total_market_value_ars"] is None
    assert mixed["total_market_value_usd"] is None
    assert Decimal(str(mixed["subtotal_ars"])) == Decimal("165000.00")
    assert Decimal(str(mixed["subtotal_usd"])) == Decimal("884.50")

    # /evaluate, /rebalance, /tail-risk return 409
    assert (
        await async_client.get(f"/api/v1/portfolios/{pid}/evaluate", headers=headers)
    ).status_code == 409
    assert (
        await async_client.post(
            f"/api/v1/portfolios/{pid}/rebalance",
            headers=headers,
            json={"targets": [{"ticker": "GGAL", "target_weight": 50.0}]},
        )
    ).status_code == 409
    assert (
        await async_client.post(f"/api/v1/portfolios/{pid}/tail-risk", headers=headers)
    ).status_code == 409

    # /optimize/minimum-variance and /optimize/risk-parity do NOT require FX
    assert (
        await async_client.post(
            f"/api/v1/portfolios/{pid}/optimize/minimum-variance", headers=headers
        )
    ).status_code == 200
    assert (
        await async_client.post(f"/api/v1/portfolios/{pid}/optimize/risk-parity", headers=headers)
    ).status_code == 200

    # Single-currency ARS portfolio without FX evaluates cleanly without false CRITICAL
    ars_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={
            "name": "Solo ARS",
            "cash_balance_ars": "100000.00",
            "holdings": [
                {
                    "ticker": "GGAL",
                    "quantity": "10",
                    "average_buy_price": "6000.00",
                    "current_price": "6500.00",
                    "currency": "ARS",
                }
            ],
        },
    )
    assert ars_res.status_code == 201
    ars_pid = ars_res.json()["id"]
    ars_eval = await async_client.get(f"/api/v1/portfolios/{ars_pid}/evaluate", headers=headers)
    assert ars_eval.status_code == 200
    assert not any("exception" in r["details"] for r in ars_eval.json()["results"])


async def test_api_holdings_unknown_ticker_422_unverified_clear_and_backtest_source(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, headers = await _create_trader(session_factory)
    p_res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Manual & Backtest", "cash_balance_ars": "1000000.00"},
    )
    assert p_res.status_code == 201
    pid = p_res.json()["id"]

    # Unknown ticker without valid asset_type -> 422
    bad_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "ZZZUNKNOWN",
            "quantity": "10",
            "average_buy_price": "100",
            "current_price": "100",
        },
    )
    assert bad_res.status_code == 422

    # Seed TX26 with price_scale_unverified=True, then clear via POST /holdings
    async with session_factory() as session:
        tx26 = AssetModel(
            ticker="TX26",
            name="Boncer TX26",
            asset_type="BOND_SOVEREIGN",
            currency="ARS",
            sector="GOVERNMENT",
            price_unit=100,
        )
        session.add(tx26)
        await session.flush()
        session.add(
            HoldingModel(
                portfolio_id=pid,
                asset_ticker="TX26",
                quantity=Decimal("1000"),
                average_buy_price=Decimal("1250.00"),
                current_price=Decimal("1250.00"),
                price_scale_unverified=True,
            )
        )
        await session.commit()

    before = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert before["holdings"][0]["scale_warning"] is not None

    fix_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "TX26",
            "quantity": "1000",
            "average_buy_price": "1250.00",
            "current_price": "1250.00",
            "currency": "ARS",
            "expected_version": before["holdings"][0]["version"],
        },
    )
    assert fix_res.status_code == 201
    assert fix_res.json()["scale_warning"] is None

    # Order create + execute with AL30 divides by price_unit=100
    open_utc = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)  # 14:00 ART (BYMA open)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: open_utc))
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            "AL30": {
                "price": 83870.0,
                "previous_close": 83000.0,
                "source": "YAHOO_LIVE",
                "observed_at": open_utc.isoformat(),
                "market_time": open_utc.isoformat(),
            }
        },
    )
    ord_res = await async_client.post(
        "/api/v1/orders",
        headers=headers,
        json={
            "portfolio_id": pid,
            "ticker": "AL30",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 1000,
            "price": "83870.00",
        },
    )
    assert ord_res.status_code == 201
    assert Decimal(str(ord_res.json()["delta_amount"])) == Decimal("838700.00")

    exec_res = await async_client.post(
        f"/api/v1/orders/{ord_res.json()['id']}/execute", headers=headers
    )
    assert exec_res.status_code == 200
    async with session_factory() as session:
        port = await session.get(PortfolioModel, pid)
        assert port is not None
        assert Decimal(str(port.cash_balance_ars)) == Decimal("155387.16")
        al30_asset = await session.get(AssetModel, "AL30")
        assert al30_asset is not None
        assert al30_asset.asset_type == "BOND_SOVEREIGN"
        assert al30_asset.sector == "GOVERNMENT"
        assert al30_asset.price_unit == 100

    # Backtest returns price_series_source
    bt_gbm = await async_client.post(
        "/api/v1/backtest/run",
        headers=headers,
        json={
            "tickers": ["GGAL", "YPFD"],
            "start_date": "2026-01-01",
            "end_date": "2026-02-15",
            "initial_capital": 100000.0,
        },
    )
    assert bt_gbm.status_code == 200
    assert bt_gbm.json()["price_series_source"] == "GBM_SIMULATION"

    # Imports endpoint returns warnings when bond file is per 1 VN
    csv_bytes = b"Ticker,Cantidad,Precio,Importe,Moneda\nAL30D,2500,68.45,171125.00,USD\n"
    imp_res = await async_client.post(
        f"/api/v1/portfolios/{pid}/upload",
        headers=headers,
        files={"file": ("tenencias.csv", csv_bytes, "text/csv")},
    )
    assert imp_res.status_code == 200
    imp_data = imp_res.json()
    assert "warnings" in imp_data
    assert len(imp_data["warnings"]) >= 1
    async with session_factory() as session:
        h_al30d = (
            await session.execute(
                select(HoldingModel).where(
                    HoldingModel.portfolio_id == pid, HoldingModel.asset_ticker == "AL30D"
                )
            )
        ).scalar_one()
        assert Decimal(str(h_al30d.current_price)) == Decimal("6845.00000000")


async def _seed_asset(
    session_factory: async_sessionmaker[AsyncSession],
    ticker: str,
    *,
    asset_type: str,
    price_unit: int,
) -> None:
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker=ticker,
                name=ticker,
                asset_type=asset_type,
                currency="ARS",
                sector="OTHER",
                market="BYMA",
                price_unit=price_unit,
            )
        )
        await session.commit()


async def _create_empty_portfolio(async_client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    res = await async_client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Importación", "cash_balance_ars": "0", "cash_balance_usd": "0"},
    )
    assert res.status_code == 201
    return str(res.json()["id"])


@pytest.mark.parametrize("stored_as_unknown", [True, False])
@pytest.mark.parametrize("path", ["upload", "ingestion"])
@pytest.mark.parametrize("file_price", ["1500", "150000"])
async def test_declared_on_import_keeps_file_amount_in_the_asset_price_unit(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    path: str,
    stored_as_unknown: bool,
    file_price: str,
) -> None:
    """1000 VN worth ARS 1,500,000 stay so whatever the file scale or the stored unit is."""
    if stored_as_unknown:
        await _seed_asset(session_factory, "PNDCO", asset_type="UNKNOWN", price_unit=1)
    _, headers = await _create_trader(session_factory)
    pid = await _create_empty_portfolio(async_client, headers)

    csv_bytes = (
        "Ticker,Tipo,Cantidad,Precio Compra,Valor Inicial,Moneda\n"
        f"PNDCO,ON,1000,{file_price},1500000,ARS\n"
    ).encode()
    files = {"file": ("tenencias.csv", csv_bytes, "text/csv")}
    if path == "upload":
        res = await async_client.post(
            f"/api/v1/portfolios/{pid}/upload", headers=headers, files=files
        )
    else:
        res = await async_client.post(
            "/api/v1/ingestion/upload-report",
            headers=headers,
            files=files,
            data={"portfolio_id": pid},
        )
    assert res.status_code == 200, res.text

    detail = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    holding = detail["holdings"][0]
    assert Decimal(str(holding["total_cost_native"])) == Decimal("1500000.00")
    assert holding["asset"]["price_unit"] == (1 if stored_as_unknown else 100)
    if not stored_as_unknown:
        assert holding["asset"]["asset_type"] == "BOND_CORPORATE"


async def test_rebalance_towards_other_currency_without_real_fx_is_rejected(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, headers = await _create_trader(session_factory)
    pid = await _create_empty_portfolio(async_client, headers)
    res = await async_client.post(
        f"/api/v1/portfolios/{pid}/holdings",
        headers=headers,
        json={
            "ticker": "GGAL",
            "quantity": "100",
            "average_buy_price": "6000",
            "current_price": "6500",
            "currency": "ARS",
        },
    )
    assert res.status_code == 201

    body = {
        "targets": [
            {"ticker": "GGAL", "target_weight": "50"},
            {"ticker": "AL30D", "target_weight": "50"},
        ],
        "custom_prices": {"AL30D": "68.45"},
    }
    blocked = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true", headers=headers, json=body
    )
    assert blocked.status_code == 409
    assert "CCL" in blocked.text

    allowed = await async_client.post(
        f"/api/v1/portfolios/{pid}/rebalance?dry_run=true",
        headers=headers,
        json={**body, "fx_ccl": "1750"},
    )
    assert allowed.status_code == 200
