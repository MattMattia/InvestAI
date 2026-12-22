from datetime import date, datetime, timedelta
from typing import Any

from app.domain.models.calendar import (
    MarketExchange,
    QuoteState,
    SynchronizedPriceQuote,
)
from app.domain.services.fx_service import FXService
from app.domain.services.session_manager import (
    MarketCalendarId,
    MultiCalendarSessionManager,
)


class MarketCalendarService:
    """
    Service for financial market calendar verification and cross-exchange price synchronization.
    Supports BYMA (Argentina) and NYSE/NASDAQ (US), applying deterministic forward-fill
    and stale-state tagging during cross-market holiday divergences.

    Trading-day lookups delegate to MultiCalendarSessionManager as the single source of truth.
    """

    def __init__(
        self,
        fx_service: FXService | None = None,
        session_manager: MultiCalendarSessionManager | None = None,
    ) -> None:
        self.fx_service = fx_service or FXService()
        self._session_manager = session_manager or MultiCalendarSessionManager()

    def is_market_open(
        self,
        exchange: MarketExchange | str,
        dt: datetime | date,
    ) -> bool:
        """
        Determines if a given exchange is open for trading on a specified date/datetime.
        Returns False for weekends and recognized market holidays.
        """
        d = dt.date() if isinstance(dt, datetime) else dt
        ex_str = exchange.value if isinstance(exchange, MarketExchange) else str(exchange).upper()
        if ex_str == "BYMA":
            return self._session_manager.is_trading_day(MarketCalendarId.BYMA_EQUITY, d)
        if ex_str in {"NYSE", "NASDAQ"}:
            return self._session_manager.is_trading_day(MarketCalendarId.US_EQUITIES_23X5, d)
        raise ValueError(f"Exchange no soportado: {exchange}")

    def get_last_trading_day(
        self,
        exchange: MarketExchange | str,
        from_date: datetime | date,
    ) -> date:
        """
        Returns the most recent active trading day strictly on or before from_date.
        """
        current = from_date.date() if isinstance(from_date, datetime) else from_date
        while not self.is_market_open(exchange, current):
            current -= timedelta(days=1)
        return current

    def synchronize_asset_prices(
        self,
        ticker: str,
        byma_quote: float | int | dict[str, Any],
        nyse_quote: float | int | dict[str, Any],
        target_date: date | datetime,
        conversion_ratio: float | int | str = 1.0,
    ) -> SynchronizedPriceQuote:
        """
        Cross-market synchronization of dual-listed asset prices (BYMA CEDEAR vs US Underlying).
        Applies deterministic Forward-Fill when one exchange is closed on local holiday,
        marking quotes as ACTIVE or STALE_MARKET_CLOSED and calculating the effective CCL.
        """
        d = target_date.date() if isinstance(target_date, datetime) else target_date

        # Extract numeric prices
        byma_px = float(byma_quote["price"] if isinstance(byma_quote, dict) else byma_quote)
        nyse_px = float(nyse_quote["price"] if isinstance(nyse_quote, dict) else nyse_quote)

        byma_open = self.is_market_open(MarketExchange.BYMA, d)
        nyse_open = self.is_market_open(MarketExchange.NYSE, d)

        byma_status = QuoteState.ACTIVE if byma_open else QuoteState.STALE_MARKET_CLOSED
        nyse_status = QuoteState.ACTIVE if nyse_open else QuoteState.STALE_MARKET_CLOSED

        is_stale = (byma_status == QuoteState.STALE_MARKET_CLOSED) or (
            nyse_status == QuoteState.STALE_MARKET_CLOSED
        )
        stale_reasons = []

        if not byma_open and nyse_open:
            stale_reasons.append(
                "Plaza BYMA cerrada por feriado local; precio en ARS forward-filled."
            )
        elif byma_open and not nyse_open:
            stale_reasons.append(
                "Plaza NYSE/NASDAQ cerrada por feriado en EE.UU.; precio en USD forward-filled."
            )
        elif not byma_open and not nyse_open:
            stale_reasons.append("Ambas plazas cerradas por feriado o fin de semana.")

        stale_reason = " ".join(stale_reasons) if stale_reasons else None

        # Compute implicit CCL if both prices are valid
        implicit_ccl = None
        if byma_px > 0 and nyse_px > 0:
            implicit_ccl = self.fx_service.calculate_implicit_ccl(
                cedear_price_ars=byma_px,
                underlying_price_usd=nyse_px,
                conversion_ratio=conversion_ratio,
            )

        return SynchronizedPriceQuote(
            ticker=ticker.upper().strip(),
            target_date=d,
            byma_price=round(byma_px, 2),
            nyse_price=round(nyse_px, 2),
            byma_status=byma_status,
            nyse_status=nyse_status,
            is_stale=is_stale,
            implicit_ccl=implicit_ccl,
            stale_reason=stale_reason,
        )
