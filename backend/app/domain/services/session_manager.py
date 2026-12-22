"""
Pure Layer 1 multi-calendar session manager for BYMA, US 23/5, and Crypto 24/7 (L-08, T-2.1.2).

Framework-agnostic: standard library and market_calendars_data only.
Every datetime input must be timezone-aware; every next_transition_at output is UTC.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.services.market_calendars_data import (
    BYMA_COMPLETE_YEARS,
    US_COMPLETE_YEARS,
    byma_early_close,
    is_byma_holiday,
    is_us_early_close,
    is_us_holiday,
)

ART_TZ = ZoneInfo("America/Argentina/Buenos_Aires")
ET_TZ = ZoneInfo("America/New_York")

DEFAULT_US_OVERNIGHT_EFFECTIVE_FROM = datetime(2026, 12, 6, 21, 0, tzinfo=ET_TZ)
DEFAULT_BYMA_EXTENDED_CLOSE_START = date(2026, 11, 2)

_CRYPTO_ASSET_TYPES: frozenset[str] = frozenset({"CRYPTO", "DEFI"})
_CRYPTO_MARKETS: frozenset[str] = frozenset({"CRYPTO", "BINANCE", "COINBASE", "CEX", "DEX"})
_FIXED_INCOME_ASSET_TYPES: frozenset[str] = frozenset(
    {
        "BOND",
        "BOND_SOVEREIGN",
        "BOND_CORPORATE",
        "TREASURY_BILL",
        "FIXED_INCOME",
        "ON",
        "LECAP",
        "BONCAP",
    }
)
_BYMA_FIXED_INCOME_MARKETS: frozenset[str] = frozenset({"BYMA", "BCBA", "MERVAL", "MAE"})
_BYMA_EQUITY_MARKETS: frozenset[str] = frozenset({"BYMA", "BCBA", "MERVAL"})
_US_MARKETS: frozenset[str] = frozenset({"NYSE", "NASDAQ", "ARCA", "NYSE_ARCA", "AMEX", "US"})
_EQUITY_ASSET_TYPES: frozenset[str] = frozenset({"STOCK", "EQUITY", "ETF"})

_MAX_TRANSITION_SEARCH_DAYS = 31


def utc_now() -> datetime:
    """Return the current UTC timezone-aware datetime."""
    return datetime.now(UTC)


def _require_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _normalize_optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _format_hhmm(value: time) -> str:
    return f"{value.hour:02d}:{value.minute:02d}"


class MarketCalendarId(StrEnum):
    """Supported market calendars."""

    BYMA_EQUITY = "BYMA_EQUITY"
    BYMA_FIXED_INCOME = "BYMA_FIXED_INCOME"
    US_EQUITIES_23X5 = "US_EQUITIES_23X5"
    CRYPTO_24X7 = "CRYPTO_24X7"


class SessionState(StrEnum):
    """Mutually exclusive trading session states under half-open [start, end) intervals."""

    CORE = "CORE"
    OVERNIGHT = "OVERNIGHT"
    PRE_MARKET = "PRE_MARKET"
    POST_MARKET = "POST_MARKET"
    MAINTENANCE = "MAINTENANCE"
    CONTINUOUS_24X7 = "CONTINUOUS_24X7"
    CLOSED = "CLOSED"


@dataclass(frozen=True, slots=True)
class CalendarResolution:
    """Deterministic calendar mapping for an instrument."""

    calendar: MarketCalendarId
    is_fallback: bool = False


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """Immutable schedule configuration for regulatory and seasonal adjustments."""

    us_overnight_enabled: bool = True
    us_overnight_effective_from: datetime = DEFAULT_US_OVERNIGHT_EFFECTIVE_FROM
    byma_equity_close_overrides: tuple[tuple[date, date, time], ...] = ()
    byma_extended_close_start_date: date = DEFAULT_BYMA_EXTENDED_CLOSE_START
    byma_open: time = time(10, 30)
    byma_equity_close_standard: time = time(18, 0)
    byma_equity_close_dst: time = time(17, 0)
    byma_fixed_income_close: time = time(17, 0)
    us_overnight_start: time = time(21, 0)
    us_pre_market_start: time = time(4, 0)
    us_core_start: time = time(9, 30)
    us_core_close: time = time(16, 0)
    us_post_market_close: time = time(20, 0)
    us_early_core_close: time = time(13, 0)
    us_early_post_market_close: time = time(17, 0)

    def __post_init__(self) -> None:
        _require_aware(self.us_overnight_effective_from, "us_overnight_effective_from")
        for start_d, end_d, _ in self.byma_equity_close_overrides:
            if start_d > end_d:
                raise ValueError(f"byma_equity_close_overrides range invalid: {start_d} > {end_d}")


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """Immutable snapshot of a market calendar's session state at an instant."""

    calendar: MarketCalendarId
    state: SessionState
    is_trading_active: bool
    expects_new_prices: bool
    next_transition_at: datetime | None
    next_state: SessionState | None
    session_open_local: str | None
    session_close_local: str | None
    calendar_data_complete: bool


class MultiCalendarSessionManager:
    """
    Deterministic, stateless-clock session manager across BYMA, US 23/5, and Crypto 24/7.

    All interval boundaries follow half-open [start, end) semantics so every instant
    maps to exactly one SessionState without overlap or gaps.
    """

    def __init__(
        self,
        clock: Callable[[], datetime] = utc_now,
        config: SessionConfig | None = None,
        holiday_overrides: Mapping[MarketCalendarId, Iterable[date]] | None = None,
        catalog: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._clock = clock
        self._config = config or SessionConfig()
        self._us_overnight_effective_utc = self._config.us_overnight_effective_from.astimezone(UTC)
        self._holiday_overrides: dict[MarketCalendarId, frozenset[date]] = {
            cal: frozenset(dates) for cal, dates in (holiday_overrides or {}).items()
        }
        self._catalog: dict[str, Mapping[str, Any]] = {
            k.strip().upper(): v for k, v in (catalog or {}).items() if isinstance(k, str)
        }

    # ------------------------------------------------------------------
    # Calendar assignment
    # ------------------------------------------------------------------

    @staticmethod
    def _match_resolution_rules(
        asset_type: str | None,
        market: str | None,
        yahoo_symbol: str | None,
    ) -> MarketCalendarId | None:
        # 1. Crypto
        if asset_type in _CRYPTO_ASSET_TYPES or market in _CRYPTO_MARKETS:
            return MarketCalendarId.CRYPTO_24X7
        # 2. CEDEARs always trade in ARS on BYMA even when underlying is US-listed
        if asset_type == "CEDEAR":
            return MarketCalendarId.BYMA_EQUITY
        # 3. BYMA fixed income
        if asset_type in _FIXED_INCOME_ASSET_TYPES and (
            market is None or market in _BYMA_FIXED_INCOME_MARKETS
        ):
            return MarketCalendarId.BYMA_FIXED_INCOME
        # 4. Direct US markets
        if market in _US_MARKETS:
            return MarketCalendarId.US_EQUITIES_23X5
        # 5. BYMA equity by market or .BA Yahoo suffix
        if asset_type in _EQUITY_ASSET_TYPES and (
            market in _BYMA_EQUITY_MARKETS
            or (yahoo_symbol is not None and yahoo_symbol.endswith(".BA"))
        ):
            return MarketCalendarId.BYMA_EQUITY
        return None

    def resolve_calendar(
        self,
        ticker: str,
        asset_type: str | None = None,
        market: str | None = None,
        yahoo_symbol: str | None = None,
    ) -> CalendarResolution:
        """Resolve an instrument's MarketCalendarId deterministically from existing metadata."""
        norm_ticker = ticker.strip().upper()
        norm_type = _normalize_optional_str(asset_type)
        norm_market = _normalize_optional_str(market)
        norm_yahoo = _normalize_optional_str(yahoo_symbol)

        matched = self._match_resolution_rules(norm_type, norm_market, norm_yahoo)
        if matched is not None:
            return CalendarResolution(calendar=matched, is_fallback=False)

        # Rule 6: if asset_type was not supplied and ticker is in the injected catalog, retry.
        if norm_type is None and norm_ticker in self._catalog:
            entry = self._catalog[norm_ticker]
            entry_type = _normalize_optional_str(entry.get("asset_type"))
            entry_market = (
                norm_market
                if norm_market is not None
                else _normalize_optional_str(entry.get("market"))
            )
            entry_yahoo = (
                norm_yahoo
                if norm_yahoo is not None
                else _normalize_optional_str(entry.get("yahoo_symbol"))
            )
            matched = self._match_resolution_rules(entry_type, entry_market, entry_yahoo)
            if matched is not None:
                return CalendarResolution(calendar=matched, is_fallback=False)

        return CalendarResolution(calendar=MarketCalendarId.BYMA_EQUITY, is_fallback=True)

    # ------------------------------------------------------------------
    # Trading days and holiday rules
    # ------------------------------------------------------------------

    def is_trading_day(self, calendar: MarketCalendarId, target_date: date) -> bool:
        """Return True if target_date is an active trading date for calendar."""
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return True
        if target_date.weekday() >= 5:
            return False
        if target_date in self._holiday_overrides.get(calendar, frozenset()):
            return False
        if calendar in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME):
            return not is_byma_holiday(target_date)
        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            return not is_us_holiday(target_date)
        raise ValueError(f"Unsupported calendar: {calendar}")

    def _is_year_complete(self, calendar: MarketCalendarId, year: int) -> bool:
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return True
        if calendar in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME):
            return year in BYMA_COMPLETE_YEARS
        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            return year in US_COMPLETE_YEARS
        raise ValueError(f"Unsupported calendar: {calendar}")

    # ------------------------------------------------------------------
    # Schedule windows
    # ------------------------------------------------------------------

    def _byma_equity_default_close(self, target_date: date) -> time:
        """Prevailing BYMA equity close without half-day truncation."""
        for start_d, end_d, override_close in self._config.byma_equity_close_overrides:
            if start_d <= target_date <= end_d:
                return override_close
        if target_date < self._config.byma_extended_close_start_date:
            return self._config.byma_equity_close_dst
        # Seasonal alignment with US DST evaluated at 12:00 America/New_York on target_date.
        ny_noon = datetime(
            target_date.year, target_date.month, target_date.day, 12, 0, tzinfo=ET_TZ
        )
        if ny_noon.utcoffset() == timedelta(hours=-4):
            return self._config.byma_equity_close_dst
        return self._config.byma_equity_close_standard

    def _byma_equity_close(self, target_date: date) -> time:
        base_close = self._byma_equity_default_close(target_date)
        for start_d, end_d, _ in self._config.byma_equity_close_overrides:
            if start_d <= target_date <= end_d:
                return base_close
        early = byma_early_close(target_date)
        if early is not None:
            return min(base_close, early)
        return base_close

    def _byma_fixed_income_close(self, target_date: date) -> time:
        base_close = self._config.byma_fixed_income_close
        early = byma_early_close(target_date)
        if early is not None:
            return min(base_close, early)
        return base_close

    def _us_day_closes(self, target_date: date) -> tuple[time, time]:
        if is_us_early_close(target_date):
            return self._config.us_early_core_close, self._config.us_early_post_market_close
        return self._config.us_core_close, self._config.us_post_market_close

    def _us_overnight_active_at(self, moment_utc: datetime) -> bool:
        return self._config.us_overnight_enabled and moment_utc >= self._us_overnight_effective_utc

    # ------------------------------------------------------------------
    # State evaluation & transitions
    # ------------------------------------------------------------------

    def now(self) -> datetime:
        """Current instant from the injected clock, as aware UTC."""
        return self._resolve_instant(None)

    def _resolve_instant(self, at: datetime | None) -> datetime:
        raw = self._clock() if at is None else at
        return _require_aware(raw, "at").astimezone(UTC)

    def _state_at_utc(self, calendar: MarketCalendarId, moment_utc: datetime) -> SessionState:
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return SessionState.CONTINUOUS_24X7

        if calendar in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME):
            local_dt = moment_utc.astimezone(ART_TZ)
            local_date = local_dt.date()
            if not self.is_trading_day(calendar, local_date):
                return SessionState.CLOSED
            local_time = local_dt.time()
            close_time = (
                self._byma_equity_close(local_date)
                if calendar is MarketCalendarId.BYMA_EQUITY
                else self._byma_fixed_income_close(local_date)
            )
            if self._config.byma_open <= local_time < close_time:
                return SessionState.CORE
            return SessionState.CLOSED

        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            local_dt = moment_utc.astimezone(ET_TZ)
            local_date = local_dt.date()
            local_time = local_dt.time()
            today_open = self.is_trading_day(calendar, local_date)
            tomorrow_open = self.is_trading_day(calendar, local_date + timedelta(days=1))
            overnight_active = self._us_overnight_active_at(moment_utc)
            core_close, post_close = self._us_day_closes(local_date)

            if local_time < self._config.us_pre_market_start:
                if today_open and overnight_active:
                    return SessionState.OVERNIGHT
                return SessionState.CLOSED
            if local_time < self._config.us_core_start:
                return SessionState.PRE_MARKET if today_open else SessionState.CLOSED
            if local_time < core_close:
                return SessionState.CORE if today_open else SessionState.CLOSED
            if local_time < post_close:
                return SessionState.POST_MARKET if today_open else SessionState.CLOSED
            if local_time < self._config.us_post_market_close:
                return SessionState.CLOSED
            if local_time < self._config.us_overnight_start:
                if today_open and tomorrow_open and overnight_active:
                    return SessionState.MAINTENANCE
                return SessionState.CLOSED
            if tomorrow_open and overnight_active:
                return SessionState.OVERNIGHT
            return SessionState.CLOSED

        raise ValueError(f"Unsupported calendar: {calendar}")

    def _day_cutpoints_utc(self, calendar: MarketCalendarId, local_date: date) -> list[datetime]:
        if calendar in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME):
            close_time = (
                self._byma_equity_close(local_date)
                if calendar is MarketCalendarId.BYMA_EQUITY
                else self._byma_fixed_income_close(local_date)
            )
            times = {time(0, 0), self._config.byma_open, close_time}
            return sorted(
                datetime(
                    local_date.year,
                    local_date.month,
                    local_date.day,
                    t.hour,
                    t.minute,
                    t.second,
                    t.microsecond,
                    tzinfo=ART_TZ,
                    fold=0,
                ).astimezone(UTC)
                for t in times
            )

        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            core_close, post_close = self._us_day_closes(local_date)
            times = {
                time(0, 0),
                self._config.us_pre_market_start,
                self._config.us_core_start,
                core_close,
                post_close,
                self._config.us_post_market_close,
                self._config.us_overnight_start,
            }
            cutpoints = [
                datetime(
                    local_date.year,
                    local_date.month,
                    local_date.day,
                    t.hour,
                    t.minute,
                    t.second,
                    t.microsecond,
                    tzinfo=ET_TZ,
                    fold=0,
                ).astimezone(UTC)
                for t in times
            ]
            if self._config.us_overnight_enabled:
                day_start_utc = datetime(
                    local_date.year, local_date.month, local_date.day, 0, 0, tzinfo=ET_TZ, fold=0
                ).astimezone(UTC)
                next_day = local_date + timedelta(days=1)
                day_end_utc = datetime(
                    next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=ET_TZ, fold=0
                ).astimezone(UTC)
                if day_start_utc <= self._us_overnight_effective_utc < day_end_utc:
                    cutpoints.append(self._us_overnight_effective_utc)
            return sorted(set(cutpoints))

        return []

    def _next_transition_from_utc(
        self,
        calendar: MarketCalendarId,
        moment_utc: datetime,
        current_state: SessionState,
    ) -> tuple[datetime, SessionState] | None:
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return None

        tz = ET_TZ if calendar is MarketCalendarId.US_EQUITIES_23X5 else ART_TZ
        base_date = moment_utc.astimezone(tz).date()
        for day_offset in range(_MAX_TRANSITION_SEARCH_DAYS):
            candidate_date = base_date + timedelta(days=day_offset)
            for candidate_utc in self._day_cutpoints_utc(calendar, candidate_date):
                if candidate_utc <= moment_utc:
                    continue
                next_state = self._state_at_utc(calendar, candidate_utc)
                if next_state is not current_state:
                    return candidate_utc, next_state
        return None

    def _local_core_hours(
        self, calendar: MarketCalendarId, moment_utc: datetime
    ) -> tuple[str | None, str | None, int]:
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return None, None, moment_utc.year

        if calendar is MarketCalendarId.BYMA_EQUITY:
            local_date = moment_utc.astimezone(ART_TZ).date()
            close_time = (
                self._byma_equity_close(local_date)
                if self.is_trading_day(calendar, local_date)
                else self._byma_equity_default_close(local_date)
            )
            return _format_hhmm(self._config.byma_open), _format_hhmm(close_time), local_date.year

        if calendar is MarketCalendarId.BYMA_FIXED_INCOME:
            local_date = moment_utc.astimezone(ART_TZ).date()
            close_time = (
                self._byma_fixed_income_close(local_date)
                if self.is_trading_day(calendar, local_date)
                else self._config.byma_fixed_income_close
            )
            return _format_hhmm(self._config.byma_open), _format_hhmm(close_time), local_date.year

        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            local_date = moment_utc.astimezone(ET_TZ).date()
            if self.is_trading_day(calendar, local_date):
                core_close, _ = self._us_day_closes(local_date)
            else:
                core_close = self._config.us_core_close
            return (
                _format_hhmm(self._config.us_core_start),
                _format_hhmm(core_close),
                local_date.year,
            )

        raise ValueError(f"Unsupported calendar: {calendar}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_session(self, calendar: MarketCalendarId, at: datetime | None = None) -> SessionInfo:
        """Evaluate full session state and next transition for calendar at the given instant."""
        moment_utc = self._resolve_instant(at)
        state = self._state_at_utc(calendar, moment_utc)
        transition = self._next_transition_from_utc(calendar, moment_utc, state)
        open_local, close_local, local_year = self._local_core_hours(calendar, moment_utc)
        return SessionInfo(
            calendar=calendar,
            state=state,
            is_trading_active=state in (SessionState.CORE, SessionState.CONTINUOUS_24X7),
            expects_new_prices=state not in (SessionState.CLOSED, SessionState.MAINTENANCE),
            next_transition_at=transition[0] if transition is not None else None,
            next_state=transition[1] if transition is not None else None,
            session_open_local=open_local,
            session_close_local=close_local,
            calendar_data_complete=self._is_year_complete(calendar, local_year),
        )

    def get_asset_session(
        self,
        ticker: str,
        asset_type: str | None = None,
        market: str | None = None,
        yahoo_symbol: str | None = None,
        at: datetime | None = None,
    ) -> SessionInfo:
        """Resolve an instrument's calendar and return its SessionInfo."""
        resolution = self.resolve_calendar(
            ticker=ticker,
            asset_type=asset_type,
            market=market,
            yahoo_symbol=yahoo_symbol,
        )
        return self.get_session(resolution.calendar, at=at)

    def expects_new_prices(self, calendar: MarketCalendarId, at: datetime | None = None) -> bool:
        """Return True when the calendar is in a session expected to produce new market prices."""
        moment_utc = self._resolve_instant(at)
        state = self._state_at_utc(calendar, moment_utc)
        return state not in (SessionState.CLOSED, SessionState.MAINTENANCE)

    def next_transition(
        self, calendar: MarketCalendarId, at: datetime | None = None
    ) -> tuple[datetime, SessionState] | None:
        """Return (next_transition_at_utc, next_state) or None for continuous 24/7 calendars."""
        moment_utc = self._resolve_instant(at)
        state = self._state_at_utc(calendar, moment_utc)
        return self._next_transition_from_utc(calendar, moment_utc, state)
