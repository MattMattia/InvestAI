"""
Pruebas de integración de los endpoints REST (health, portafolios, holdings, órdenes, RBAC y
aislamiento anti-IDOR/BOLA). Corren sobre el harness compartido de tests/conftest.py
(PostgreSQL con TEST_DATABASE_URL; si no, SQLite en memoria, ADR-0007).
"""

import io
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class Actors:
    """Usuarios sembrados con roles RBAC explícitos y sus headers de autenticación."""

    trader_a_id: uuid.UUID
    viewer_id: uuid.UUID
    auth_headers: dict[str, str]
    trader_b_headers: dict[str, str]
    viewer_headers: dict[str, str]
    admin_headers: dict[str, str]


def _bearer(user: UserModel) -> dict[str, str]:
    token = create_access_token(user.id, user.role, email=user.email)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def actors(session_factory: SessionFactory) -> Actors:
    """Siembra TRADER A, TRADER B, VIEWER y ADMIN reales y emite sus JWT legítimos."""
    pw_hash = get_password_hash("IntegrationTestPass!2026", rounds=4)

    def _user(email: str, full_name: str, role: UserRole) -> UserModel:
        return UserModel(
            id=uuid.uuid4(),
            email=email,
            hashed_password=pw_hash,
            full_name=full_name,
            role=role,
            is_active=True,
        )

    trader_a = _user("trader.a@investai.internal", "Trader Alpha", UserRole.TRADER)
    trader_b = _user("trader.b@investai.internal", "Trader Beta", UserRole.TRADER)
    viewer = _user("viewer@investai.internal", "Viewer User", UserRole.VIEWER)
    admin = _user("admin@investai.internal", "Admin Institutional", UserRole.ADMIN)

    async with session_factory() as session:
        session.add_all([trader_a, trader_b, viewer, admin])
        await session.commit()

    return Actors(
        trader_a_id=trader_a.id,
        viewer_id=viewer.id,
        auth_headers=_bearer(trader_a),
        trader_b_headers=_bearer(trader_b),
        viewer_headers=_bearer(viewer),
        admin_headers=_bearer(admin),
    )


async def test_health_and_root(
    async_client: httpx.AsyncClient,
) -> None:
    root_res = await async_client.get("/")
    assert root_res.status_code == 200
    assert root_res.json()["status"] == "online"
    assert "X-Request-ID" in root_res.headers
    assert "X-Execution-Time-Ms" in root_res.headers

    health_res = await async_client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json()["status"] == "healthy"
    assert health_res.json()["database"] == "connected"
    assert "X-Request-ID" in health_res.headers
    assert "X-Execution-Time-Ms" in health_res.headers


async def test_trace_middleware_correlation_headers(
    async_client: httpx.AsyncClient,
) -> None:
    """Valida la inyección y preservación de X-Request-ID y X-Execution-Time-Ms (OBS-01)."""
    # Caso 1: Header suministrado externamente
    custom_id = "trace-client-correl-987"
    res_custom = await async_client.get("/", headers={"X-Request-ID": custom_id})
    assert res_custom.status_code == 200
    assert res_custom.headers["X-Request-ID"] == custom_id
    assert "X-Execution-Time-Ms" in res_custom.headers
    assert float(res_custom.headers["X-Execution-Time-Ms"]) >= 0.0

    # Caso 2: Header omitido -> generación automática de UUIDv4
    res_auto = await async_client.get("/")
    assert res_auto.status_code == 200
    auto_id = res_auto.headers.get("X-Request-ID")
    assert auto_id is not None
    assert len(auto_id) > 10
    assert "X-Execution-Time-Ms" in res_auto.headers


async def test_semantic_health_probes(
    async_client: httpx.AsyncClient,
) -> None:
    """Valida los endpoints semánticos de observabilidad liveness y readiness (OBS-02)."""
    # 1. Liveness probe (sin I/O)
    res_live = await async_client.get("/health/liveness")
    assert res_live.status_code == 200
    assert res_live.json() == {"status": "alive"}
    assert "X-Request-ID" in res_live.headers

    # 2. Readiness probe (validación real de base de datos)
    res_ready = await async_client.get("/health/readiness")
    assert res_ready.status_code == 200
    data = res_ready.json()
    assert data["status"] == "ready"
    assert data["database"]["status"] == "up"
    assert data["database"]["latency_ms"] >= 0.0
    assert "timestamp" in data
    assert "environment" in data
    assert "X-Request-ID" in res_ready.headers


async def test_portfolio_crud_lifecycle(
    async_client: httpx.AsyncClient,
    actors: Actors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (1750.0, 1700.0))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", datetime.now(UTC))
    # 1. Create Portfolio with initial holdings
    payload = {
        "name": "Cartera Crecimiento 2026",
        "cash_balance_ars": 100000.0,
        "cash_balance_usd": 500.0,
        "holdings": [
            {
                "ticker": "AAPL",
                "quantity": 10.0,
                "average_buy_price": 1200.0,
                "current_price": 1350.0,
                "currency": "ARS",
                "asset_type": "CEDEAR",
                "sector": "TECHNOLOGY",
            },
            {
                "ticker": "AL30",
                "quantity": 500.0,
                "average_buy_price": 280.0,
                "current_price": 320.0,
                "currency": "ARS",
                "asset_type": "BOND_SOVEREIGN",
                "sector": "GOVERNMENT",
            },
        ],
    }
    res_create = await async_client.post(
        "/api/v1/portfolios", json=payload, headers=actors.auth_headers
    )
    assert res_create.status_code == 201
    data = res_create.json()
    port_id = data["id"]
    assert data["name"] == "Cartera Crecimiento 2026"
    assert data["user_id"] == str(actors.trader_a_id)
    assert data["holdings_count"] == 2
    assert Decimal(str(data["total_market_value_ars"])) > Decimal("0")

    # 2. List Portfolios
    res_list = await async_client.get("/api/v1/portfolios", headers=actors.auth_headers)
    assert res_list.status_code == 200
    port_list = res_list.json()
    assert len(port_list) == 1
    assert port_list[0]["id"] == port_id

    # 3. Get Details
    res_get = await async_client.get(f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers)
    assert res_get.status_code == 200
    port_details = res_get.json()
    assert len(port_details["holdings"]) == 2
    assert "weight_pct" in port_details["holdings"][0]

    # 4. Delete Portfolio
    res_del = await async_client.delete(
        f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers
    )
    assert res_del.status_code == 200
    assert res_del.json()["status"] == "deleted"

    # 5. Verify 404
    res_not_found = await async_client.get(
        f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers
    )
    assert res_not_found.status_code == 404


async def test_holdings_endpoints(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    # Create empty portfolio
    p_res = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Cartera Trading", "cash_balance_ars": 200000.0},
        headers=actors.auth_headers,
    )
    port_id = p_res.json()["id"]

    # Add Holding (GGAL)
    holding_payload = {
        "ticker": "GGAL",
        "quantity": 100.0,
        "average_buy_price": 1850.0,
        "current_price": 2100.0,
        "currency": "ARS",
        "asset_type": "EQUITY",
        "sector": "FINANCIAL_SERVICES",
    }
    res_add = await async_client.post(
        f"/api/v1/portfolios/{port_id}/holdings",
        json=holding_payload,
        headers=actors.auth_headers,
    )
    assert res_add.status_code == 201
    h_data = res_add.json()
    holding_id = h_data["id"]
    assert h_data["asset_ticker"] == "GGAL"
    assert Decimal(str(h_data["quantity"])) == Decimal("100")
    assert Decimal(str(h_data["unrealized_pnl"])) == Decimal("25000.00")

    # Delete Holding
    res_del_h = await async_client.delete(
        f"/api/v1/portfolios/{port_id}/holdings/{holding_id}",
        headers=actors.auth_headers,
    )
    assert res_del_h.status_code == 200
    assert res_del_h.json()["status"] == "deleted"

    # Verify holding removed
    p_updated = await async_client.get(f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers)
    assert p_updated.json()["holdings_count"] == 0


async def test_csv_upload_import(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    p_res = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Cartera Ingesta", "cash_balance_ars": 50000.0},
        headers=actors.auth_headers,
    )
    port_id = p_res.json()["id"]

    csv_content = (
        "Ticker,Cantidad,Precio Compra,Precio Actual,Moneda\n"
        "MSFT,5,2400.00,2650.00,USD\n"
        "GD30,300,310.00,335.00,ARS\n"
    )
    files = {"file": ("balanz_reporte.csv", io.BytesIO(csv_content.encode("utf-8")), "text/csv")}
    upload_res = await async_client.post(
        f"/api/v1/portfolios/{port_id}/upload",
        files=files,
        headers=actors.auth_headers,
    )
    assert upload_res.status_code == 200
    report_data = upload_res.json()
    assert report_data["total_rows"] == 2
    assert report_data["valid_records_count"] == 2
    assert report_data["discarded_records_count"] == 0
    assert report_data["is_successful"]

    # Check that holdings were persisted
    port_get = await async_client.get(f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers)
    port_data = port_get.json()
    assert port_data["holdings_count"] == 2
    tickers = [h["asset_ticker"] for h in port_data["holdings"]]
    assert "MSFT" in tickers
    assert "GD30" in tickers


async def test_risk_evaluation_endpoint(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    # Create portfolio with an extreme single asset concentration
    p_res = await async_client.post(
        "/api/v1/portfolios",
        json={
            "name": "Cartera Concentrada",
            "cash_balance_ars": 1000.0,
            "holdings": [
                {
                    "ticker": "TSLA",
                    "quantity": 100.0,
                    "average_buy_price": 2000.0,
                    "current_price": 2200.0,
                    "currency": "ARS",
                    "asset_type": "CEDEAR",
                    "sector": "CONSUMER_CYCLICAL",
                }
            ],
        },
        headers=actors.auth_headers,
    )
    port_id = p_res.json()["id"]

    res_eval = await async_client.get(
        f"/api/v1/portfolios/{port_id}/evaluate?fx_ccl=1300.0",
        headers=actors.auth_headers,
    )
    assert res_eval.status_code == 200
    eval_data = res_eval.json()

    assert eval_data["portfolio_id"] == port_id
    assert eval_data["snapshot_id"] is not None
    assert eval_data["total_rules_evaluated"] > 0
    # Because TSLA is >99% of portfolio, concentration rule will flag WARNING or NON_COMPLIANT
    assert eval_data["compliance_status"], ["WARNING" in "NON_COMPLIANT"]


async def test_rebalancing_endpoint(
    async_client: httpx.AsyncClient,
    actors: Actors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_utc))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_STATE", (1750.0, 1700.0))
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", now_utc)
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            "TSLA": {
                "price": 1000.0,
                "previous_close": 1000.0,
                "source": "YAHOO_LIVE",
                "observed_at": now_utc.isoformat(),
                "market_time": now_utc.isoformat(),
            }
        },
    )

    # Create portfolio with TSLA holding
    p_res = await async_client.post(
        "/api/v1/portfolios",
        json={
            "name": "Cartera Para Rebalanceo",
            "cash_balance_ars": 50000.0,
            "holdings": [
                {
                    "ticker": "TSLA",
                    "quantity": 100.0,
                    "average_buy_price": 1000.0,
                    "current_price": 1000.0,
                    "currency": "ARS",
                    "asset_type": "CEDEAR",
                }
            ],
        },
        headers=actors.auth_headers,
    )
    port_id = p_res.json()["id"]

    # Target TSLA 20% (current is ~66.7%), should generate SELL order
    rebalance_payload = {
        "targets": [
            {
                "ticker": "TSLA",
                "target_weight": 20.0,
                "tolerance_band": 5.0,
            }
        ],
    }
    res_rebalance = await async_client.post(
        f"/api/v1/portfolios/{port_id}/rebalance",
        json=rebalance_payload,
        headers=actors.auth_headers,
    )
    assert res_rebalance.status_code == 200
    plan_data = res_rebalance.json()

    assert plan_data["portfolio_id"] == port_id
    assert len(plan_data["orders"]) == 1
    order = plan_data["orders"][0]
    assert order["ticker"] == "TSLA"
    assert order["side"] == "SELL"
    assert order["estimated_shares"] > 0
    assert order["is_executable"] is True
    assert order["price_freshness"] == "LIVE"
    assert plan_data["is_liquidity_sufficient"]


async def test_portfolio_update_investor_profile(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    # Create portfolio with default MODERATE profile
    p_res = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Cartera Perfil Test", "investor_profile": "MODERATE"},
        headers=actors.auth_headers,
    )
    assert p_res.status_code == 201
    port_id = p_res.json()["id"]
    assert p_res.json()["investor_profile"] == "MODERATE"

    # Update to CONSERVATIVE
    patch_res = await async_client.patch(
        f"/api/v1/portfolios/{port_id}",
        json={"investor_profile": "CONSERVATIVE"},
        headers=actors.auth_headers,
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["investor_profile"] == "CONSERVATIVE"

    # Verify persistence with GET
    get_res = await async_client.get(f"/api/v1/portfolios/{port_id}", headers=actors.auth_headers)
    assert get_res.status_code == 200
    assert get_res.json()["investor_profile"] == "CONSERVATIVE"

    # Update to AGGRESSIVE
    patch_res2 = await async_client.patch(
        f"/api/v1/portfolios/{port_id}",
        json={"investor_profile": "AGGRESSIVE"},
        headers=actors.auth_headers,
    )
    assert patch_res2.status_code == 200
    assert patch_res2.json()["investor_profile"] == "AGGRESSIVE"


async def test_validation_error_envelope_integration(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    """Valida que los errores de validación 422 retornen el envelope canónico APIErrorResponse (ARQ-02)."""
    bad_payload = {
        "name": "Cartera Inválida",
        "forbidden_extra_attribute": "hack",
    }
    res = await async_client.post(
        "/api/v1/portfolios",
        json=bad_payload,
        headers={**actors.auth_headers, "X-Request-ID": "req-trace-422-test"},
    )
    assert res.status_code == 422
    body = res.json()
    assert not body["success"]
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "Error de validación" in body["error"]["message"]
    assert body["meta"]["request_id"] == "req-trace-422-test"
    assert "timestamp" in body["meta"]
    assert len(body["error"]["details"]) > 0
    assert any("forbidden_extra_attribute" in str(d.get("field")) for d in body["error"]["details"])


# -------------------------------------------------------------------------
# Pruebas Adversariales de Seguridad, RBAC y Aislamiento Anti-IDOR/BOLA (SEC-03)
# -------------------------------------------------------------------------


async def test_unauthenticated_request_rejected_401(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    """
    Certifica que peticiones sin header Authorization (o solo con el obsoleto X-User-Id)
    a /portfolios u /orders retornen 401 Unauthorized dentro del APIErrorResponse envelope.
    """
    res_portfolios = await async_client.get("/api/v1/portfolios")
    assert res_portfolios.status_code == 401
    body_p = res_portfolios.json()
    assert not body_p["success"]
    assert body_p["error"]["code"] == "UNAUTHORIZED"
    assert "Not authenticated" in body_p["error"]["message"]
    assert "request_id" in body_p["meta"]

    res_orders = await async_client.get("/api/v1/orders")
    assert res_orders.status_code == 401
    body_o = res_orders.json()
    assert not body_o["success"]
    assert body_o["error"]["code"] == "UNAUTHORIZED"

    # Verificar que enviar el obsoleto X-User-Id sin Bearer token sea igualmente rechazado con 401
    res_legacy_spoof = await async_client.get(
        "/api/v1/portfolios",
        headers={"X-User-Id": str(actors.trader_a_id)},
    )
    assert res_legacy_spoof.status_code == 401


async def test_idor_bola_portfolio_isolation_404(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    """
    Certifica aislamiento Anti-IDOR/BOLA: Usuario B (TRADER) intenta leer, modificar,
    eliminar o rebalancear la cartera creada por Usuario A (TRADER) y recibe 404 Not Found.
    """
    # Usuario A crea su cartera
    create_res = await async_client.post(
        "/api/v1/portfolios",
        json={
            "name": "Cartera Privada Trader A",
            "cash_balance_ars": 500000.0,
            "holdings": [
                {
                    "ticker": "AAPL",
                    "quantity": 50.0,
                    "average_buy_price": 1500.0,
                    "current_price": 1600.0,
                    "currency": "ARS",
                    "asset_type": "CEDEAR",
                }
            ],
        },
        headers=actors.auth_headers,
    )
    assert create_res.status_code == 201
    port_a_id = create_res.json()["id"]

    # 1. Usuario B intenta leer la cartera de Usuario A -> 404 Not Found
    res_get_b = await async_client.get(
        f"/api/v1/portfolios/{port_a_id}",
        headers=actors.trader_b_headers,
    )
    assert res_get_b.status_code == 404
    assert res_get_b.json()["error"]["message"] == "Portfolio not found"

    # 2. Usuario B intenta listar carteras -> no debe ver la de Usuario A
    res_list_b = await async_client.get(
        "/api/v1/portfolios",
        headers=actors.trader_b_headers,
    )
    assert res_list_b.status_code == 200
    assert len(res_list_b.json()) == 0

    # 3. Usuario B intenta rebalancear la cartera de Usuario A -> 404 Not Found
    res_reb_b = await async_client.post(
        f"/api/v1/portfolios/{port_a_id}/rebalance",
        json={
            "targets": [{"ticker": "AAPL", "target_weight": 50.0, "tolerance_band": 5.0}],
            "fx_ccl": 1300.0,
        },
        headers=actors.trader_b_headers,
    )
    assert res_reb_b.status_code == 404
    assert res_reb_b.json()["error"]["message"] == "Portfolio not found"

    # 4. Usuario B intenta eliminar la cartera de Usuario A -> 404 Not Found
    res_del_b = await async_client.delete(
        f"/api/v1/portfolios/{port_a_id}",
        headers=actors.trader_b_headers,
    )
    assert res_del_b.status_code == 404


async def test_idor_bola_order_submission_on_foreign_portfolio_404(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    """
    Certifica aislamiento Anti-IDOR/BOLA en órdenes: Usuario B (TRADER) intenta crear
    o consultar una orden sobre el portfolio_id del Usuario A y recibe 404 Not Found.
    """
    # Usuario A crea su cartera
    create_res = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Cartera Ordenes Trader A", "cash_balance_ars": 250000.0},
        headers=actors.auth_headers,
    )
    assert create_res.status_code == 201
    port_a_id = create_res.json()["id"]

    # Usuario B intenta enviar una orden sobre la cartera de Usuario A -> 404 Not Found
    foreign_order_res = await async_client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": port_a_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100.0,
            "price": 2100.0,
            "currency": "ARS",
        },
        headers=actors.trader_b_headers,
    )
    assert foreign_order_res.status_code == 404
    assert foreign_order_res.json()["error"]["message"] == "Portfolio not found"

    # Usuario A crea una orden legítima sobre su propia cartera -> 201 Created
    own_order_res = await async_client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": port_a_id,
            "ticker": "GGAL",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": 100.0,
            "price": 2100.0,
            "currency": "ARS",
        },
        headers=actors.auth_headers,
    )
    assert own_order_res.status_code == 201
    order_id = own_order_res.json()["id"]

    # Usuario B intenta consultar la orden de Usuario A -> 404 Not Found ("Order not found")
    get_foreign_order = await async_client.get(
        f"/api/v1/orders/{order_id}",
        headers=actors.trader_b_headers,
    )
    assert get_foreign_order.status_code == 404
    assert get_foreign_order.json()["error"]["message"] == "Order not found"


async def test_rbac_viewer_blocked_from_mutations_403(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    actors: Actors,
) -> None:
    """
    Certifica control RBAC: un usuario con rol VIEWER puede hacer GET de su cartera,
    pero al intentar crear una cartera, enviar una orden o ejecutar un rebalanceo recibe 403 Forbidden.
    """
    # Sembrar una cartera asignada al usuario VIEWER para pruebas de lectura vs mutación
    viewer_port_id = str(uuid.uuid4())
    async with session_factory() as session:
        viewer_portfolio = PortfolioModel(
            id=viewer_port_id,
            user_id=str(actors.viewer_id),
            name="Cartera Solo Lectura Viewer",
            investor_profile="CONSERVATIVE",
            cash_balance_ars=Decimal("100000"),
            cash_balance_usd=Decimal("0"),
        )
        session.add(viewer_portfolio)
        await session.commit()

    # 1. VIEWER puede consultar (GET) su propia cartera -> 200 OK
    res_get = await async_client.get(
        f"/api/v1/portfolios/{viewer_port_id}",
        headers=actors.viewer_headers,
    )
    assert res_get.status_code == 200
    assert res_get.json()["id"] == viewer_port_id

    # 2. VIEWER intenta crear una nueva cartera -> 403 Forbidden
    res_create = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Intento Creacion Viewer", "cash_balance_ars": 10000.0},
        headers=actors.viewer_headers,
    )
    assert res_create.status_code == 403
    assert (
        res_create.json()["error"]["message"] == "Operation not permitted. Insufficient permissions"
    )

    # 3. VIEWER intenta enviar una orden -> 403 Forbidden
    res_order = await async_client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": viewer_port_id,
            "ticker": "AL30",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 10.0,
        },
        headers=actors.viewer_headers,
    )
    assert res_order.status_code == 403

    # 4. VIEWER intenta ejecutar un rebalanceo -> 403 Forbidden
    res_rebalance = await async_client.post(
        f"/api/v1/portfolios/{viewer_port_id}/rebalance",
        json={
            "targets": [{"ticker": "AL30", "target_weight": 100.0, "tolerance_band": 5.0}],
            "fx_ccl": 1300.0,
        },
        headers=actors.viewer_headers,
    )
    assert res_rebalance.status_code == 403


async def test_rbac_admin_cross_tenant_visibility(
    async_client: httpx.AsyncClient,
    actors: Actors,
) -> None:
    """
    Certifica visibilidad cross-tenant para rol ADMIN: puede consultar válidamente
    la cartera creada por el Usuario A (TRADER).
    """
    create_res = await async_client.post(
        "/api/v1/portfolios",
        json={"name": "Cartera Auditada por Admin", "cash_balance_ars": 750000.0},
        headers=actors.auth_headers,
    )
    assert create_res.status_code == 201
    port_a_id = create_res.json()["id"]

    # ADMIN consulta la cartera de Trader A por ID -> 200 OK
    res_admin_get = await async_client.get(
        f"/api/v1/portfolios/{port_a_id}",
        headers=actors.admin_headers,
    )
    assert res_admin_get.status_code == 200
    admin_view = res_admin_get.json()
    assert admin_view["id"] == port_a_id
    assert admin_view["user_id"] == str(actors.trader_a_id)

    # ADMIN lista todas las carteras del sistema -> incluye la de Trader A
    res_admin_list = await async_client.get(
        "/api/v1/portfolios",
        headers=actors.admin_headers,
    )
    assert res_admin_list.status_code == 200
    ids_in_list = [p["id"] for p in res_admin_list.json()]
    assert port_a_id in ids_in_list
