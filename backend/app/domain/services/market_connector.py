"""
Interfaz canónica y excepciones de dominio para conectores de datos de mercado (Módulo 6 - Fase 2).
Define la abstracción desacoplada para proveedores de cotizaciones en tiempo real y series históricas.
"""

from abc import ABC, abstractmethod
from datetime import date

from app.schemas.market_data import MarketBarDTO, MarketQuoteDTO, Timeframe


class MarketDataConnectorError(Exception):
    """Excepción base para anomalías y fallos en conectores de datos de mercado."""

    pass


class TickerNotFoundError(MarketDataConnectorError):
    """Lanzada cuando un activo o ticker no existe o no fue hallado en el proveedor (HTTP 404)."""

    pass


class RateLimitExceededError(MarketDataConnectorError):
    """Lanzada cuando se agotan los reintentos tras alcanzar el límite de tasa del proveedor (HTTP 429)."""

    pass


class SecuritySSRFViolationError(MarketDataConnectorError):
    """Lanzada cuando una dirección o URL de destino viola las restricciones defensivas anti-SSRF."""

    pass


def _is_timeout_exception(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    return any(
        cls.__name__ == "TimeoutException" and cls.__module__.startswith("httpx")
        for cls in type(error).__mro__
    )


def classify_connector_outcome(
    *,
    status_code: int | None = None,
    error: BaseException | None = None,
    parsed: bool = True,
) -> str:
    """
    Clasifica un intento saliente hacia un proveedor de datos de mercado dentro de un
    conjunto acotado de resultados, sin importar clientes HTTP en la capa de dominio.
    """
    if error is not None:
        if isinstance(error, SecuritySSRFViolationError):
            return "ssrf_blocked"
        if _is_timeout_exception(error):
            return "timeout"
        return "other"

    if status_code == 200:
        return "success" if parsed else "parse_error"
    if status_code == 429:
        return "rate_limited"
    if status_code is not None:
        return "http_error"
    return "other"


class BaseMarketConnector(ABC):
    """
    Contrato abstracto canónico para proveedores de datos de mercado.
    Permite desacoplar el dominio financiero de la infraestructura de red subyacente.
    """

    @abstractmethod
    async def get_quote(self, ticker: str) -> MarketQuoteDTO:
        """
        Obtiene la última cotización operada en tiempo real para el ticker indicado.

        Parámetros:
        -----------
        ticker: Símbolo o especie del activo (ej. 'GGAL', 'AAPL', 'AL30').

        Retorna:
        --------
        MarketQuoteDTO: Cotización atómica inmutable y validada.
        """
        pass

    @abstractmethod
    async def get_historical_bars(
        self,
        ticker: str,
        start_date: date,
        end_date: date,
        timeframe: Timeframe = Timeframe.D1,
    ) -> list[MarketBarDTO]:
        """
        Obtiene el histórico de barras OHLCV para el rango temporal e intervalo solicitado.

        Parámetros:
        -----------
        ticker: Símbolo o especie del activo.
        start_date: Fecha inicial inclusiva.
        end_date: Fecha final inclusiva.
        timeframe: Granularidad temporal de las velas (ej. '1d', '1h', '5m').

        Retorna:
        --------
        List[MarketBarDTO]: Lista de barras OHLCV ordenadas cronológicamente.
        """
        pass
