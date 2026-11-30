"""
Pruebas de integración para el endpoint REST de Backtesting (/api/v1/backtest/run).
Corren sobre el harness compartido de ``tests/conftest.py`` (PostgreSQL con
``TEST_DATABASE_URL``; si no, SQLite en memoria, ADR-0007).
"""

import uuid

import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

TRADER_EMAIL = "backtest.trader@investai.internal"


@pytest.fixture
async def auth_headers(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, str]:
    """Siembra el trader del backtest y devuelve su cabecera Authorization."""
    trader_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            UserModel(
                id=trader_id,
                email=TRADER_EMAIL,
                hashed_password=get_password_hash("StrongBacktestPass!123", rounds=4),
                full_name="Backtest Trader",
                role=UserRole.TRADER,
                is_active=True,
            )
        )
        await session.commit()
    token = create_access_token(subject=trader_id, role=UserRole.TRADER, email=TRADER_EMAIL)
    return {"Authorization": f"Bearer {token}"}


async def test_run_backtest_endpoint_success(
    async_client: httpx.AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Valida la ejecución exitosa de un backtest con precios generados automáticamente (GBM)."""
    payload = {
        "initial_capital": 300_000.0,
        "tickers": ["AAPL", "GGAL", "AL30"],
        "start_date": "2024-01-02",
        "end_date": "2024-12-31",
        "rebalance_frequency": "MONTHLY",
        "risk_free_rate": 0.04,
        "optimization_method": "MINIMUM_VARIANCE",
        "friction_config": {
            "alyc_commission_rate": 0.005,
            "min_commission_fee": 10.0,
            "include_vat": True,
            "vat_rate": 0.21,
            "market_fee_rate": 0.0009,
            "slippage_rate": 0.001,
        },
    }

    response = await async_client.post(
        "/api/v1/backtest/run",
        json=payload,
        headers=auth_headers,
    )
    assert response.status_code == 200

    data = response.json()
    assert "config" in data
    assert "metrics" in data
    assert "snapshots" in data
    assert "orders" in data

    # 1. Configuración reflejada
    assert data["config"]["initial_capital"] == 300_000.0
    assert data["config"]["tickers"] == ["AAPL", "AL30", "GGAL"]  # Ordenados y normalizados

    # 2. Métricas consolidadas
    metrics = data["metrics"]
    assert "total_return" in metrics
    assert "cagr" in metrics
    assert "annualized_volatility" in metrics
    assert "sharpe_ratio" in metrics
    assert "sortino_ratio" in metrics
    assert "max_drawdown" in metrics
    assert "calmar_ratio" in metrics
    assert "total_frictions" in metrics

    assert metrics["annualized_volatility"] > 0.0
    assert metrics["max_drawdown"] >= 0.0
    assert metrics["total_frictions"] > 0.0

    # 3. Snapshots diarios
    assert len(data["snapshots"]) > 200
    first_snap = data["snapshots"][0]
    assert first_snap["date"] == "2024-01-02"
    assert first_snap["portfolio_value"] > 0.0

    # 4. Historial de órdenes
    assert len(data["orders"]) > 0
    for order in data["orders"]:
        assert order["state"] in ["FILLED", "REJECTED"]


async def test_run_backtest_with_custom_prices(
    async_client: httpx.AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Valida el endpoint cuando el cliente suministra su propio diccionario de cotizaciones."""
    custom_prices = {
        "AAPL": {
            "2024-01-02": 150.0,
            "2024-01-03": 152.0,
            "2024-01-04": 151.0,
            "2024-01-05": 155.0,
            "2024-01-08": 160.0,
        },
        "GGAL": {
            "2024-01-02": 2000.0,
            "2024-01-03": 2050.0,
            "2024-01-04": 2020.0,
            "2024-01-05": 2100.0,
            "2024-01-08": 2150.0,
        },
    }

    payload = {
        "initial_capital": 100_000.0,
        "tickers": ["AAPL", "GGAL"],
        "start_date": "2024-01-02",
        "end_date": "2024-01-08",
        "rebalance_frequency": "DAILY",
        "custom_prices": custom_prices,
    }

    response = await async_client.post(
        "/api/v1/backtest/run",
        json=payload,
        headers=auth_headers,
    )
    assert response.status_code == 200

    data = response.json()
    assert len(data["snapshots"]) == 5
    assert data["snapshots"][0]["date"] == "2024-01-02"
    assert data["snapshots"][-1]["date"] == "2024-01-08"


async def test_run_backtest_invalid_dates_returns_400(
    async_client: httpx.AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Valida que un rango de fechas invertido retorne HTTP 400 Bad Request."""
    payload = {
        "initial_capital": 100_000.0,
        "tickers": ["AAPL"],
        "start_date": "2024-12-31",
        "end_date": "2024-01-01",
    }
    response = await async_client.post(
        "/api/v1/backtest/run",
        json=payload,
        headers=auth_headers,
    )
    assert response.status_code == 400
    body = response.json()
    msg = body.get("detail") or body.get("error", {}).get("message", "")
    assert "debe ser estrictamente anterior" in msg


async def test_run_backtest_empty_tickers_returns_422(
    async_client: httpx.AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Valida que tickers vacíos o inválidos retornen error de validación 422."""
    payload = {
        "initial_capital": 100_000.0,
        "tickers": ["   "],
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }
    response = await async_client.post(
        "/api/v1/backtest/run",
        json=payload,
        headers=auth_headers,
    )
    assert response.status_code == 422


async def test_run_backtest_extra_fields_returns_422(
    async_client: httpx.AsyncClient, auth_headers: dict[str, str]
) -> None:
    """Valida que enviar campos no autorizados retorne error de validación 422 bajo APIErrorResponse (SEC-01 / ARQ-01 / ARQ-02)."""
    payload = {
        "initial_capital": 100_000.0,
        "tickers": ["AAPL"],
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "unauthorized_extra_field": "hacker_payload",
    }
    response = await async_client.post(
        "/api/v1/backtest/run",
        json=payload,
        headers=auth_headers,
    )
    assert response.status_code == 422
    data = response.json()
    assert not data["success"]
    assert data["error"]["code"] == "VALIDATION_ERROR"
    assert "meta" in data
    assert "request_id" in data["meta"]
    assert any("unauthorized_extra_field" in str(d.get("field")) for d in data["error"]["details"])
