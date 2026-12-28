"""
Pure Layer 1 deterministic CEDEAR overnight gap calculator (L-09, T-2.1.5).

Computes theoretical ARS parity and percentage gap against the last official BYMA close
using exact Decimal arithmetic (never float in intermediate steps).

Invariant: output is strictly informational (``informational_only=True``) and must never
be used for order settlement or portfolio valuation. Zero HTTP, SQLAlchemy, or global
mutable state imports.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from enum import StrEnum
from typing import Any

from app.domain.services.cedear_catalog import CEDEAR_SPECS, CedearSpec
from app.domain.services.data_freshness import DataFreshness, FreshnessPolicy, freshness_status
from app.domain.services.session_manager import (
    ART_TZ,
    MarketCalendarId,
    MultiCalendarSessionManager,
    SessionState,
)

logger = logging.getLogger("investai.cedear_gap")

_INTERMEDIATE_PRECISION = 28
_RATIO_CHECK_PRECISION = 50
_DISPLAY_QUANTUM = Decimal("0.01")
_HUNDRED = Decimal("100")
# Prices and rates outside [1e-8, 1e12) do not fit Numeric(20, 8): treated as missing data.
_MIN_PLAUSIBLE = Decimal("1e-8")
_MAX_PLAUSIBLE = Decimal("1e12")
_SUSPECT_BOUND_NUM = Decimal("145")  # Exact 1.45 = 145 / 100 (symmetric check without division)
_SUSPECT_BOUND_DEN = Decimal("100")

_BYMA_CLOSE_DELAY_BUFFER = timedelta(minutes=20)
_BYMA_CLOSE_MAX_AGE = timedelta(days=7)
_US_MARKET_TIME_MAX_AGE = timedelta(hours=96)
_YAHOO_COVERED_US_SESSIONS: frozenset[SessionState] = frozenset(
    {SessionState.PRE_MARKET, SessionState.CORE, SessionState.POST_MARKET}
)


class CedearGapReason(StrEnum):
    """Ordered reasons why an overnight CEDEAR gap is not displayed (Spec 02 §2.2)."""

    BYMA_MARKET_OPEN = "BYMA_MARKET_OPEN"
    UNCONFIRMED_RATIO = "UNCONFIRMED_RATIO"
    NO_REAL_BYMA_CLOSE = "NO_REAL_BYMA_CLOSE"
    STALE_BYMA_CLOSE = "STALE_BYMA_CLOSE"
    NO_REAL_CCL = "NO_REAL_CCL"
    STALE_CCL = "STALE_CCL"
    NO_US_PRICE = "NO_US_PRICE"
    US_PRICE_NOT_AFTER_BYMA_CLOSE = "US_PRICE_NOT_AFTER_BYMA_CLOSE"
    STALE_US_PRICE = "STALE_US_PRICE"
    RATIO_SUSPECT = "RATIO_SUSPECT"


@dataclass(frozen=True, slots=True)
class CedearOvernightGapResult:
    """Immutable informational result for a single CEDEAR overnight gap evaluation."""

    ticker: str
    underlying_ticker: str | None
    ratio: Decimal | None
    theoretical_price_ars: Decimal | None
    gap_nominal_ars: Decimal | None
    gap_pct: Decimal | None
    byma_close_ars: Decimal | None
    byma_close_at: datetime | None
    us_price_usd: Decimal | None
    us_price_at: datetime | None
    us_price_session: SessionState | None
    us_current_session: SessionState
    ccl_rate: Decimal | None
    ccl_observed_at: datetime | None
    ccl_source: str | None
    overnight_source_available: bool
    gap_reason: CedearGapReason | None
    informational_only: bool = True
    theoretical_currency: str = "ARS"
    us_currency: str = "USD"


def _require_aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _optional_aware_utc(value: datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    return _require_aware_utc(value, name)


def _parse_positive_decimal(value: Any) -> Decimal | None:
    """Coerce a plausible positive number to Decimal; return None on any invalid/extreme value."""
    if isinstance(value, bool) or not isinstance(value, Decimal | int | float | str):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):  # ValueError: int above the str() digit limit
        return None
    if not dec.is_finite() or not _MIN_PLAUSIBLE <= dec < _MAX_PLAUSIBLE:
        return None
    return dec


def _round_display(value: Decimal) -> Decimal:
    """Round to 0.01 half-up; adding zero turns a rounded -0.00 into 0.00."""
    return value.quantize(_DISPLAY_QUANTUM, rounding=ROUND_HALF_UP) + Decimal("0")


def _resolve_byma_close_utc(
    session_manager: MultiCalendarSessionManager,
    session_date: date | None,
) -> datetime | None:
    """Resolve the official BYMA equity close instant (UTC) for a valid BYMA trading date."""
    if session_date is None:
        return None
    if not session_manager.is_trading_day(MarketCalendarId.BYMA_EQUITY, session_date):
        return None
    noon_art = datetime(
        session_date.year, session_date.month, session_date.day, 12, 0, tzinfo=ART_TZ
    )
    info = session_manager.get_session(MarketCalendarId.BYMA_EQUITY, at=noon_art)
    if not info.session_close_local or ":" not in info.session_close_local:
        return None
    hh_str, mm_str = info.session_close_local.split(":", 1)
    close_art = datetime(
        session_date.year,
        session_date.month,
        session_date.day,
        int(hh_str),
        int(mm_str),
        tzinfo=ART_TZ,
    )
    return close_art.astimezone(UTC)


def _is_ratio_suspect(
    us_price_usd: Decimal,
    ccl_rate: Decimal,
    byma_close_ars: Decimal,
    ratio: Decimal,
) -> bool:
    """
    Exact symmetric ratio check without dividing by 1.45:
    returns True iff theoretical / byma > 1.45 or theoretical / byma < 1 / 1.45.
    Exact 1.45 and exact 1 / 1.45 are allowed (return False).
    """
    with localcontext() as ctx:
        ctx.prec = _RATIO_CHECK_PRECISION
        num = us_price_usd * ccl_rate
        den = byma_close_ars * ratio
        too_high = num * _SUSPECT_BOUND_DEN > den * _SUSPECT_BOUND_NUM
        too_low = num * _SUSPECT_BOUND_NUM < den * _SUSPECT_BOUND_DEN
        return too_high or too_low


class CedearOvernightGapCalculator:
    """
    Pure, deterministic calculator for CEDEAR projected overnight gap outside BYMA core hours.

    Holds only an instance-scoped bounded cache to deduplicate ``cedear_gap_ratio_suspect``
    warnings per (ticker, session_date) without unbounded memory growth.
    """

    def __init__(
        self,
        *,
        session_manager: MultiCalendarSessionManager | None = None,
        freshness_policy: FreshnessPolicy | None = None,
        specs: Mapping[str, CedearSpec] | None = None,
        max_warning_cache: int = 512,
    ) -> None:
        if max_warning_cache < 1:
            raise ValueError("max_warning_cache must be >= 1")
        self._session_manager = session_manager or MultiCalendarSessionManager()
        self._freshness_policy = freshness_policy or FreshnessPolicy()
        self._specs: Mapping[str, CedearSpec] = specs if specs is not None else CEDEAR_SPECS
        self._max_warning_cache = max_warning_cache
        self._warned_suspect_keys: OrderedDict[tuple[str, date], None] = OrderedDict()

    def _warn_ratio_suspect_once(
        self,
        ticker: str,
        session_date: date,
        ratio: Decimal,
    ) -> None:
        key = (ticker, session_date)
        if key in self._warned_suspect_keys:
            self._warned_suspect_keys.move_to_end(key)
            return
        self._warned_suspect_keys[key] = None
        while len(self._warned_suspect_keys) > self._max_warning_cache:
            self._warned_suspect_keys.popitem(last=False)
        logger.warning(
            "cedear_gap_ratio_suspect ticker=%s session_date=%s ratio=%s",
            ticker,
            session_date.isoformat(),
            ratio,
        )

    def calculate(
        self,
        *,
        ticker: str,
        now: datetime,
        byma_close_ars: Decimal | int | float | str | None = None,
        byma_session_date: date | None = None,
        byma_observed_at: datetime | None = None,
        byma_is_real: bool = True,
        ccl_rate: Decimal | int | float | str | None = None,
        ccl_observed_at: datetime | None = None,
        ccl_source: str | None = "DOLARAPI_CCL",
        us_price_usd: Decimal | int | float | str | None = None,
        us_market_time: datetime | None = None,
        us_observed_at: datetime | None = None,
        spec_override: CedearSpec | None = None,
    ) -> CedearOvernightGapResult:
        """Evaluate theoretical ARS parity and projected gap against last official BYMA close."""
        now_utc = _require_aware_utc(now, "now")
        byma_obs_utc = _optional_aware_utc(byma_observed_at, "byma_observed_at")
        ccl_obs_utc = _optional_aware_utc(ccl_observed_at, "ccl_observed_at")
        us_mt_utc = _optional_aware_utc(us_market_time, "us_market_time")
        us_obs_utc = _optional_aware_utc(us_observed_at, "us_observed_at")

        norm_ticker = (ticker or "").strip().upper()
        mgr = self._session_manager
        byma_session = mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=now_utc)
        us_current_session = mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=now_utc).state
        overnight_source_available = us_current_session in _YAHOO_COVERED_US_SESSIONS

        spec = spec_override if spec_override is not None else self._specs.get(norm_ticker)
        underlying = spec.underlying_ticker if spec is not None else None
        ratio_dec = (
            _parse_positive_decimal(spec.ratio)
            if (spec is not None and spec.is_confirmed)
            else None
        )

        byma_close_dec = _parse_positive_decimal(byma_close_ars) if byma_is_real else None
        byma_close_at = _resolve_byma_close_utc(mgr, byma_session_date) if byma_is_real else None

        ccl_dec = _parse_positive_decimal(ccl_rate) if ccl_obs_utc is not None else None
        effective_ccl_source = (
            ccl_source if (ccl_dec is not None and ccl_obs_utc is not None) else None
        )

        us_price_dec = _parse_positive_decimal(us_price_usd)
        us_price_session = (
            mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=us_mt_utc).state
            if us_mt_utc is not None
            else None
        )

        def _reject(reason: CedearGapReason) -> CedearOvernightGapResult:
            return CedearOvernightGapResult(
                ticker=norm_ticker,
                underlying_ticker=underlying,
                ratio=ratio_dec,
                theoretical_price_ars=None,
                gap_nominal_ars=None,
                gap_pct=None,
                byma_close_ars=byma_close_dec,
                byma_close_at=byma_close_at,
                us_price_usd=us_price_dec,
                us_price_at=us_mt_utc,
                us_price_session=us_price_session,
                us_current_session=us_current_session,
                ccl_rate=ccl_dec,
                ccl_observed_at=ccl_obs_utc,
                ccl_source=effective_ccl_source,
                overnight_source_available=overnight_source_available,
                gap_reason=reason,
            )

        # 1. BYMA regular session open -> gap not shown
        if byma_session.state is SessionState.CORE:
            return _reject(CedearGapReason.BYMA_MARKET_OPEN)

        # 2. Confirmed CEDEAR ratio required
        if spec is None or not spec.is_confirmed or ratio_dec is None:
            return _reject(CedearGapReason.UNCONFIRMED_RATIO)

        # 3. Real BYMA close (valid trading day, observed >= close + 20m, age <= 7d)
        if (
            not byma_is_real
            or byma_close_dec is None
            or byma_close_at is None
            or byma_obs_utc is None
            or byma_session_date is None
            or byma_obs_utc < byma_close_at + _BYMA_CLOSE_DELAY_BUFFER
        ):
            return _reject(CedearGapReason.NO_REAL_BYMA_CLOSE)
        if now_utc - byma_close_at > _BYMA_CLOSE_MAX_AGE:
            return _reject(CedearGapReason.STALE_BYMA_CLOSE)

        # 4. Real, non-stale independent CCL (DolarApi)
        if ccl_obs_utc is None or ccl_dec is None:
            return _reject(CedearGapReason.NO_REAL_CCL)
        if (
            freshness_status(ccl_obs_utc, now_utc, self._freshness_policy).data_freshness
            is DataFreshness.STALE
        ):
            return _reject(CedearGapReason.STALE_CCL)

        # 5. Real US underlying price
        if us_price_dec is None or us_mt_utc is None or us_obs_utc is None:
            return _reject(CedearGapReason.NO_US_PRICE)

        # 6. US price must be strictly posterior to official BYMA close
        if us_mt_utc <= byma_close_at:
            return _reject(CedearGapReason.US_PRICE_NOT_AFTER_BYMA_CLOSE)

        # 7. US fetch freshness (<= 600s) and market-time age (<= 96h)
        if (
            freshness_status(us_obs_utc, now_utc, self._freshness_policy).data_freshness
            is DataFreshness.STALE
        ):
            return _reject(CedearGapReason.STALE_US_PRICE)
        if now_utc - us_mt_utc > _US_MARKET_TIME_MAX_AGE:
            return _reject(CedearGapReason.STALE_US_PRICE)

        # 8. Symmetric ratio sanity check (exact 1.45 and 1/1.45 allowed; beyond -> RATIO_SUSPECT)
        if _is_ratio_suspect(us_price_dec, ccl_dec, byma_close_dec, ratio_dec):
            self._warn_ratio_suspect_once(norm_ticker, byma_session_date, ratio_dec)
            return _reject(CedearGapReason.RATIO_SUSPECT)

        # Exact Decimal calculation; rounding to 0.01 ROUND_HALF_UP only at the end
        with localcontext() as ctx:
            ctx.prec = _INTERMEDIATE_PRECISION
            theoretical_exact = (us_price_dec * ccl_dec) / ratio_dec
            diff_exact = theoretical_exact - byma_close_dec
            gap_pct_exact = (diff_exact / byma_close_dec) * _HUNDRED

            theoretical_ars = _round_display(theoretical_exact)
            gap_nominal_ars = _round_display(diff_exact)
            gap_pct = _round_display(gap_pct_exact)

        return CedearOvernightGapResult(
            ticker=norm_ticker,
            underlying_ticker=underlying,
            ratio=ratio_dec,
            theoretical_price_ars=theoretical_ars,
            gap_nominal_ars=gap_nominal_ars,
            gap_pct=gap_pct,
            byma_close_ars=byma_close_dec,
            byma_close_at=byma_close_at,
            us_price_usd=us_price_dec,
            us_price_at=us_mt_utc,
            us_price_session=us_price_session,
            us_current_session=us_current_session,
            ccl_rate=ccl_dec,
            ccl_observed_at=ccl_obs_utc,
            ccl_source=effective_ccl_source,
            overnight_source_available=overnight_source_available,
            gap_reason=None,
        )
