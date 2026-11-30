"""
Pruebas de integración para los Controladores REST de Mercado y Backtesting (Módulo 6 - Fase 4).
Verifica conformidad con Universal Envelope (APIResponse / APIErrorResponse),
validaciones defensivas (regex de tickers, consistencia de fechas, ratios),
resolución de dependencias vía app.dependency_overrides,
cálculo de MEP/CCL y adaptación canónica para BacktestEngine.
Corren sobre el harness compartido de tests/conftest.py (PostgreSQL con
TEST_DATABASE_URL; si no, SQLite en memoria, ADR-0007).
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from app.api.deps import (
    get_current_active_user,
    get_market_service,
    get_optional_active_user,
)
from app.domain.services.backtest_engine import BacktestEngine, bars_to_price_history
from app.domain.services.market_connector import (
    BaseMarketConnector,
    RateLimitExceededError,
    TickerNotFoundError,
)
from app.domain.services.market_history_service import MarketHistoryService
from app.infrastructure.market_data.quote_cache import InMemoryQuoteCache
from app.main import app as fastapi_app
from app.models.user import UserModel
from app.schemas.backtest import BacktestConfig, RebalanceFrequency
from app.schemas.market_data import (
    MarketBarDTO,
    MarketQuoteDTO,
    Timeframe,
)
from app.schemas.user import UserRole
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]


class MockMarketDataConnector(BaseMarketConnector):
    """Conector de mercado simulado para pruebas de integración de endpoints."""

    def __init__(self):
        self.quote_calls = {}
        self.bars_calls = {}
        self.quotes_db = {}
        self.bars_db = {}

    def add_quote(self, quote: MarketQuoteDTO):
        self.quotes_db[quote.ticker.upper()] = quote

    def add_bars(self, ticker: str, bars: list[MarketBarDTO]):
        self.bars_db[ticker.upper()] = bars

    async def get_quote(self, ticker: str) -> MarketQuoteDTO:
        norm = ticker.strip().upper()
        self.quote_calls[norm] = self.quote_calls.get(norm, 0) + 1
        if norm == "RATELIMIT":
            raise RateLimitExceededError("Rate limit excedido por el proveedor")
        if norm not in self.quotes_db:
            raise TickerNotFoundError(f"Ticker '{norm}' no encontrado")
        return self.quotes_db[norm]

    async def get_historical_bars(
        self,
        ticker: str,
        start_date: date,
        end_date: date,
        timeframe: Timeframe = Timeframe.D1,
    ) -> list[MarketBarDTO]:
        norm = ticker.strip().upper()
        self.bars_calls[norm] = self.bars_calls.get(norm, 0) + 1
        if norm == "RATELIMIT":
            raise RateLimitExceededError("Rate limit excedido por el proveedor")
        if norm not in self.bars_db:
            raise TickerNotFoundError(f"Ticker '{norm}' no encontrado")
        return [b for b in self.bars_db[norm] if start_date <= b.timestamp.date() <= end_date]


@pytest.fixture
def mock_connector() -> MockMarketDataConnector:
    """Conector simulado poblado con cotizaciones base y series históricas de GGAL y AAPL."""
    connector = MockMarketDataConnector()

    now = datetime.now(UTC)
    for ticker, price, bid, ask, volume in (
        ("AL30", "120000.00", "119500.00", "120500.00", "50000"),
        ("AL30D", "100.00", "99.50", "100.50", "15000"),
        ("GGAL", "4500.00", "4480.00", "4520.00", "30000"),
        ("GGAL-US", "45.00", "44.80", "45.20", "8000"),
    ):
        connector.add_quote(
            MarketQuoteDTO(
                ticker=ticker,
                price=Decimal(price),
                bid=Decimal(bid),
                ask=Decimal(ask),
                volume=Decimal(volume),
                timestamp=now,
            )
        )

    start_d = date(2024, 1, 1)
    ggal_bars = []
    aapl_bars = []
    for i in range(15):
        d = start_d + timedelta(days=i)
        ts = datetime(d.year, d.month, d.day, 17, 0, 0, tzinfo=UTC)
        ggal_bars.append(
            MarketBarDTO(
                timestamp=ts,
                open=Decimal(str(100.0 + i * 1.5)),
                high=Decimal(str(105.0 + i * 1.5)),
                low=Decimal(str(99.0 + i * 1.5)),
                close=Decimal(str(102.0 + i * 1.5)),
                volume=Decimal("1000"),
            )
        )
        aapl_bars.append(
            MarketBarDTO(
                timestamp=ts,
                open=Decimal(str(180.0 + i * 0.8)),
                high=Decimal(str(185.0 + i * 0.8)),
                low=Decimal(str(178.0 + i * 0.8)),
                close=Decimal(str(182.0 + i * 0.8)),
                volume=Decimal("5000"),
            )
        )
    connector.add_bars("GGAL", ggal_bars)
    connector.add_bars("AAPL", aapl_bars)
    return connector


@pytest.fixture(autouse=True)
def _market_overrides(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    mock_connector: MockMarketDataConnector,
) -> Iterator[None]:
    """
    Reemplaza el servicio de mercado y la autenticación sobre async_client (que ya
    sobreescribe get_db_session con el harness compartido). Solo retira sus propias claves.
    """
    test_cache = InMemoryQuoteCache(ttl_seconds=30.0)

    def _override_get_market_service() -> MarketHistoryService:
        return MarketHistoryService(
            connector=mock_connector,
            session=session_factory(),
            cache=test_cache,
        )

    # Authentication is covered by test_api_market_quotes_perimeter.py
    # TRADER: the date-range history mode persists bars and rejects VIEWER
    user = UserModel(email="market_tests@investai.com", is_active=True, role=UserRole.TRADER)
    overrides = {
        get_market_service: _override_get_market_service,
        get_current_active_user: lambda: user,
        get_optional_active_user: lambda: user,
    }
    fastapi_app.dependency_overrides.update(overrides)
    try:
        yield
    finally:
        for key in overrides:
            fastapi_app.dependency_overrides.pop(key, None)


async def test_get_quote_success_and_envelope(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 200 OK, envelope canónico, campos tipados y header X-Request-ID."""
    response = await async_client.get("/api/v1/market/quote/AL30")
    assert response.status_code == 200

    data = response.json()
    assert data["success"]
    assert "meta" in data
    assert "request_id" in data["meta"]
    assert "X-Request-ID" in response.headers

    quote = data["data"]
    assert quote["ticker"] == "AL30"
    assert quote["price"] == "120000.00"
    assert quote["bid"] == "119500.00"
    assert quote["ask"] == "120500.00"


async def test_get_quote_caching_hit(
    async_client: httpx.AsyncClient,
    mock_connector: MockMarketDataConnector,
) -> None:
    """Verifica que solicitudes sucesivas se resuelvan desde InMemoryQuoteCache."""
    assert mock_connector.quote_calls.get("AL30", 0) == 0

    # Primera llamada: cache miss -> consulta al conector
    res1 = await async_client.get("/api/v1/market/quote/AL30")
    assert res1.status_code == 200
    assert mock_connector.quote_calls.get("AL30") == 1

    # Segunda llamada: cache hit -> no incrementa llamadas al conector
    res2 = await async_client.get("/api/v1/market/quote/AL30")
    assert res2.status_code == 200
    assert mock_connector.quote_calls.get("AL30") == 1


async def test_get_quote_invalid_ticker_regex(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 422 con código INVALID_TICKER_FORMAT ante tickers inválidos."""
    response = await async_client.get("/api/v1/market/quote/invalid@ticker")
    assert response.status_code == 422

    data = response.json()
    assert not data["success"]
    assert data["error"]["code"] == "INVALID_TICKER_FORMAT"
    assert any(d["field"] == "ticker" for d in data["error"]["details"])


async def test_get_quote_not_found(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 404 con código TICKER_NOT_FOUND para instrumentos inexistentes."""
    response = await async_client.get("/api/v1/market/quote/NOTFOUND")
    assert response.status_code == 404

    data = response.json()
    assert not data["success"]
    assert data["error"]["code"] == "TICKER_NOT_FOUND"


async def test_get_quote_rate_limit(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 429 con código RATE_LIMIT_EXCEEDED cuando el conector reporta exceso de tasa."""
    response = await async_client.get("/api/v1/market/quote/RATELIMIT")
    assert response.status_code == 429

    data = response.json()
    assert not data["success"]
    assert data["error"]["code"] == "RATE_LIMIT_EXCEEDED"


async def test_get_history_success(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 200 OK y retorno ordenado de barras OHLCV."""
    response = await async_client.get(
        "/api/v1/market/history/GGAL?start_date=2024-01-01&end_date=2024-01-05&timeframe=1d"
    )
    assert response.status_code == 200

    data = response.json()
    assert data["success"]
    bars = data["data"]
    assert len(bars) == 5
    assert Decimal(str(bars[0]["close"])) == Decimal("102.0")
    assert Decimal(str(bars[-1]["close"])) == Decimal("108.0")


async def test_get_history_invalid_date_range(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 422 con código INVALID_DATE_RANGE cuando start_date > end_date."""
    response = await async_client.get(
        "/api/v1/market/history/GGAL?start_date=2024-01-10&end_date=2024-01-05"
    )
    assert response.status_code == 422

    data = response.json()
    assert not data["success"]
    assert data["error"]["code"] == "INVALID_DATE_RANGE"


async def test_get_history_invalid_ticker_regex(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 422 con código INVALID_TICKER_FORMAT en /history."""
    response = await async_client.get(
        "/api/v1/market/history/bad$ticker?start_date=2024-01-01&end_date=2024-01-05"
    )
    assert response.status_code == 422

    data = response.json()
    assert data["error"]["code"] == "INVALID_TICKER_FORMAT"


async def test_get_history_not_found(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 404 con TICKER_NOT_FOUND en /history."""
    response = await async_client.get(
        "/api/v1/market/history/DESCONOCIDO?start_date=2024-01-01&end_date=2024-01-05"
    )
    assert response.status_code == 404

    data = response.json()
    assert data["error"]["code"] == "TICKER_NOT_FOUND"


async def test_get_fx_mep_success(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica cálculo determinista de tipo de cambio implícito Dólar MEP."""
    response = await async_client.get("/api/v1/market/fx/mep?local_ticker=AL30&usd_ticker=AL30D")
    assert response.status_code == 200

    data = response.json()
    assert data["success"]
    fx = data["data"]
    assert fx["fx_type"] == "MEP"
    assert fx["base_ticker"] == "AL30"
    assert fx["quote_ticker"] == "AL30D"
    # 120000.00 / 100.00 = 1200.0000
    assert Decimal(fx["rate"]) == Decimal("1200.0000")
    assert fx["spread_pct"] is not None


async def test_get_fx_mep_ticker_not_found(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 404 si alguno de los activos no existe para MEP."""
    response = await async_client.get(
        "/api/v1/market/fx/mep?local_ticker=INVENTADO&usd_ticker=AL30D"
    )
    assert response.status_code == 404

    data = response.json()
    assert data["error"]["code"] == "TICKER_NOT_FOUND"


async def test_get_fx_ccl_success(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica cálculo determinista de tipo de cambio implícito Dólar CCL con ratio."""
    response = await async_client.get(
        "/api/v1/market/fx/ccl?local_ticker=GGAL&adr_ticker=GGAL-US&conversion_ratio=10"
    )
    assert response.status_code == 200

    data = response.json()
    assert data["success"]
    fx = data["data"]
    assert fx["fx_type"] == "CCL"
    assert fx["base_ticker"] == "GGAL"
    assert fx["quote_ticker"] == "GGAL-US"
    # (4500.00 * 10) / 45.00 = 1000.0000
    assert Decimal(fx["rate"]) == Decimal("1000.0000")
    assert fx["spread_pct"] is not None


async def test_get_fx_ccl_invalid_conversion_ratio(
    async_client: httpx.AsyncClient,
) -> None:
    """Verifica 422 con INVALID_CONVERSION_RATIO ante ratio no positivo."""
    response = await async_client.get(
        "/api/v1/market/fx/ccl?local_ticker=GGAL&adr_ticker=GGAL-US&conversion_ratio=-2"
    )
    assert response.status_code == 422

    data = response.json()
    assert data["error"]["code"] == "INVALID_CONVERSION_RATIO"


async def test_bars_to_price_history_and_backtest_run(
    async_client: httpx.AsyncClient,
) -> None:
    """
    Valida que el adaptador bars_to_price_history transforme fielmente las barras
    y que BacktestEngine.run simule la cartera sobre los precios adaptados.
    """
    # 1. Recuperar barras de los instrumentos
    res_ggal = await async_client.get(
        "/api/v1/market/history/GGAL?start_date=2024-01-01&end_date=2024-01-15"
    )
    res_aapl = await async_client.get(
        "/api/v1/market/history/AAPL?start_date=2024-01-01&end_date=2024-01-15"
    )
    assert res_ggal.status_code == 200
    assert res_aapl.status_code == 200

    bars_dict = {
        "GGAL": [MarketBarDTO.model_validate(b) for b in res_ggal.json()["data"]],
        "AAPL": [MarketBarDTO.model_validate(b) for b in res_aapl.json()["data"]],
    }

    # 2. Aplicar el adaptador de integración
    price_history = bars_to_price_history(bars_dict)
    assert "GGAL" in price_history
    assert "AAPL" in price_history
    assert len(price_history["GGAL"]) == 15
    assert len(price_history["AAPL"]) == 15

    # 3. Ejecutar BacktestEngine
    config = BacktestConfig(
        initial_capital=500_000.0,
        tickers=["AAPL", "GGAL"],
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 15),
        rebalance_frequency=RebalanceFrequency.WEEKLY,
        risk_free_rate=0.05,
    )
    engine = BacktestEngine(config=config)
    result = engine.run(prices_data=price_history)

    # 4. Validar resultado de simulación
    assert result is not None
    assert result.config.tickers, ["AAPL" == "GGAL"]
    assert len(result.snapshots) > 0
    assert "cagr" in result.metrics.model_dump()
    assert "sharpe_ratio" in result.metrics.model_dump()
    assert "total_return" in result.metrics.model_dump()
