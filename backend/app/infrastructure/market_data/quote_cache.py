"""
Caché en memoria para cotizaciones de mercado en tiempo real (Módulo 6 - Fase 3).
Utiliza time.monotonic() para evitar anomalías ante saltos del reloj del sistema y soporta TTL configurable.
"""

import time
from collections.abc import Callable

from app.schemas.market_data import MarketQuoteDTO


class InMemoryQuoteCache:
    """
    Caché en memoria asíncrono y liviano para MarketQuoteDTO con expiración por TTL.
    """

    def __init__(
        self,
        ttl_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ):
        self.ttl_seconds = float(ttl_seconds)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._cache: dict[str, tuple[MarketQuoteDTO, float]] = {}

    def _normalize_key(self, ticker: str) -> str:
        return ticker.strip().upper()

    async def get(self, ticker: str) -> MarketQuoteDTO | None:
        """
        Recupera la cotización si existe y aún no ha expirado su TTL.
        Retorna None si la clave no existe o si ya expiró.
        """
        key = self._normalize_key(ticker)
        entry = self._cache.get(key)
        if entry is None:
            return None

        quote, expires_at = entry
        if self._clock() >= expires_at:
            # Expired entry: lazy removal at the exact TTL boundary.
            self._cache.pop(key, None)
            return None

        return quote

    async def set(
        self,
        ticker: str,
        quote: MarketQuoteDTO,
        ttl_seconds: float | None = None,
    ) -> None:
        """
        Almacena la cotización con su tiempo límite de validez monótono.
        """
        key = self._normalize_key(ticker)
        effective_ttl = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        expires_at = self._clock() + effective_ttl
        self._cache[key] = (quote, expires_at)

    async def clear(self) -> None:
        """
        Limpia todas las entradas almacenadas en el caché.
        """
        self._cache.clear()
