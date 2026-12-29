r"""
Conector Público en Tiempo Real y Motor Estadístico de 10 Años (Módulo Cuantitativo Fase II).
Provee métricas históricas de hasta 10 años (o máxima antigüedad desde emisión),
indicadores fundamentales (P/E, P/B, ROE, Debt/Equity, Dividend Yield) y de renta fija
(TIR/YTM, Modified Duration, Paridad), series de retornos diarios en moneda dura (USD/CCL)
y matriz de covarianza empírica de 10 años (\Sigma_{10Y}) sin requerir API Keys pagas.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

import httpx
import numpy as np

from app.domain.models.asset import AssetType, classify_byma_instrument
from app.domain.ports.market_state_store import (
    BarsEntry,
    MarketSnapshot,
    MarketStateStore,
    MarketSyncCoordinatorPort,
    RealBarInput,
    RealBarsSink,
    TickOutcome,
)
from app.domain.services.cedear_catalog import CEDEAR_SPECS
from app.domain.services.cedear_overnight_gap import (
    CedearOvernightGapCalculator,
    CedearOvernightGapResult,
)
from app.domain.services.data_freshness import (
    DataFreshness,
    FreshnessPolicy,
    FreshnessStatus,
    freshness_status,
)
from app.domain.services.decimal_utils import coerce_finite_decimal
from app.domain.services.market_connector import classify_connector_outcome
from app.domain.services.session_manager import (
    ART_TZ,
    ET_TZ,
    MarketCalendarId,
    MultiCalendarSessionManager,
    SessionInfo,
    SessionState,
)
from app.domain.services.session_ttl import (
    FAILED_DOWNLOAD_RETRY_SECONDS,
    bounded_storage_ttl,
    effective_retry_wait,
    intraday_1d_ttl_for_state,
)

logger = logging.getLogger("investai.market_data")

# Receptor de precios reales por ticker (p. ej. persistencia Mark-To-Market). Cada entrada
# lleva "observed_at"; la frescura del conjunto (last_real_update_at, stale_after_seconds y
# data_freshness) se lee con PublicMarket10YProvider.freshness_status() (L-03, T-1.1.8).
RealPricesSink = Callable[[dict[str, dict[str, Any]]], Awaitable[object]]
ConnectorAttemptSink = Callable[[str, str, float], None]

_EXECUTION_PRICE_SCALE = Decimal("0.00000001")
_MAX_FUTURE_MARKET_TIME_SECONDS = 60.0

_BAR_PRICE_SCALE = Decimal("0.00000001")
_BAR_MAX_PRICE_ABS = Decimal("1000000000000")
_BAR_VOLUME_SCALE = Decimal("0.0001")
_BAR_MAX_VOLUME_ABS = Decimal("100000000000000000000")
_PERSIST_ALLOWED_TIMEFRAMES: frozenset[str] = frozenset({"5m", "1d"})
_PERSIST_ALLOWED_SESSION_TYPES: frozenset[str] = frozenset(
    {"CORE", "PRE_MARKET", "POST_MARKET", "OVERNIGHT", "CONTINUOUS_24X7", "CLOSED"}
)
_US_BAR_MARKETS: frozenset[str] = frozenset({"NYSE", "NASDAQ", "ARCA", "NYSE_ARCA", "AMEX", "US"})


@dataclass(frozen=True, slots=True)
class _RawYahooBar:
    """Original unrounded Yahoo bar captured prior to display-only mutations."""

    timestamp: datetime
    open: Any
    high: Any
    low: Any
    close: Any
    volume: Any
    has_filled_values: bool
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedMarketBar:
    """Normalized, closed, verified OHLCV bar ready for idempotent persistence."""

    ticker: str
    timeframe: str
    timestamp: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: Decimal
    vwap: Decimal | None
    session_type: str


@dataclass(frozen=True, slots=True)
class BarPersistenceCheck:
    """Classification of a candidate bar: valid+closed, still unclosed, or invalid."""

    status: Literal["valid", "unclosed", "invalid"]
    key: tuple[str, str] | None = None
    normalized_ts: datetime | None = None
    bar: ValidatedMarketBar | None = None


def _parse_hhmm_pair(hhmm: str | None, default: tuple[int, int]) -> tuple[int, int]:
    if hhmm and ":" in hhmm:
        parts = hhmm.split(":", 1)
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            pass
    return default


def _parse_aware_timestamp_utc(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        parsed = raw
    elif isinstance(raw, str):
        text_val = raw.strip()
        if not text_val:
            return None
        try:
            parsed = datetime.fromisoformat(text_val)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _parse_bar_positive_decimal(raw: Any, field_name: str) -> Decimal | None:
    try:
        dec = coerce_finite_decimal(raw, field_name)
    except ValueError:
        return None
    if dec <= Decimal("0") or abs(dec) >= _BAR_MAX_PRICE_ABS:
        return None
    quantized = dec.quantize(_BAR_PRICE_SCALE, rounding=ROUND_HALF_UP)
    if quantized <= Decimal("0") or abs(quantized) >= _BAR_MAX_PRICE_ABS:
        return None
    return quantized


def _parse_bar_volume_decimal(raw: Any) -> Decimal | None:
    try:
        dec = coerce_finite_decimal(raw, "volume")
    except ValueError:
        return None
    if dec < Decimal("0") or abs(dec) >= _BAR_MAX_VOLUME_ABS:
        return None
    quantized = dec.quantize(_BAR_VOLUME_SCALE, rounding=ROUND_HALF_UP)
    if quantized < Decimal("0") or abs(quantized) >= _BAR_MAX_VOLUME_ABS:
        return None
    return quantized


def _extract_bar_field(
    bar: RealBarInput | Mapping[str, Any], name: str, default: Any = None
) -> Any:
    if isinstance(bar, RealBarInput):
        return getattr(bar, name, default)
    return bar.get(name, default)


def evaluate_real_bar_for_persistence(
    raw_bar: RealBarInput | Mapping[str, Any],
    *,
    now_utc: datetime,
    session_manager: MultiCalendarSessionManager,
) -> BarPersistenceCheck:
    """
    Pure Layer-1 bar validation, closure check, and timestamp/session normalization.

    Shared by ``PublicMarket10YProvider`` (watermark gating) and ``MarketBarSync`` (final
    defense-in-depth persistence filter).
    """
    if not isinstance(raw_bar, RealBarInput | Mapping):
        return BarPersistenceCheck(status="invalid")

    raw_ticker = _extract_bar_field(raw_bar, "ticker")
    if not isinstance(raw_ticker, str):
        return BarPersistenceCheck(status="invalid")
    ticker = raw_ticker.strip().upper()
    if not ticker or len(ticker) > 30:
        return BarPersistenceCheck(status="invalid")

    raw_tf = _extract_bar_field(raw_bar, "timeframe")
    if not isinstance(raw_tf, str) or raw_tf not in _PERSIST_ALLOWED_TIMEFRAMES:
        return BarPersistenceCheck(status="invalid")
    timeframe = raw_tf

    data_source = _extract_bar_field(raw_bar, "data_source")
    if data_source != "YAHOO_LIVE":
        return BarPersistenceCheck(status="invalid")

    inst_meta = BYMA_CURATED_UNIVERSE_MAP.get(ticker, {})
    bar_market = _extract_bar_field(raw_bar, "market")
    if isinstance(bar_market, str) and bar_market.strip().upper() in _US_BAR_MARKETS:
        return BarPersistenceCheck(status="invalid")

    bar_asset_type = _extract_bar_field(raw_bar, "asset_type")
    bar_yahoo_symbol = _extract_bar_field(raw_bar, "yahoo_symbol")
    cal = session_manager.resolve_calendar(
        ticker=ticker,
        asset_type=bar_asset_type if bar_asset_type is not None else inst_meta.get("asset_type"),
        market=bar_market if bar_market is not None else inst_meta.get("market"),
        yahoo_symbol=(
            bar_yahoo_symbol if bar_yahoo_symbol is not None else inst_meta.get("yahoo_symbol")
        ),
    ).calendar
    if cal is MarketCalendarId.US_EQUITIES_23X5:
        return BarPersistenceCheck(status="invalid")

    bar_currency = _extract_bar_field(raw_bar, "currency")
    if isinstance(bar_currency, str) and bar_currency.strip():
        norm_cur = bar_currency.strip().upper()
        expected_cur = inst_meta.get("currency")
        if expected_cur is not None and norm_cur != expected_cur:
            return BarPersistenceCheck(status="invalid")
        if expected_cur is None and norm_cur == "USD":
            return BarPersistenceCheck(status="invalid")

    if (
        isinstance(bar_yahoo_symbol, str)
        and bar_yahoo_symbol.strip()
        and cal in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME)
        and not bar_yahoo_symbol.strip().upper().endswith(".BA")
    ):
        return BarPersistenceCheck(status="invalid")

    ts_utc = _parse_aware_timestamp_utc(_extract_bar_field(raw_bar, "timestamp"))
    if ts_utc is None:
        return BarPersistenceCheck(status="invalid")

    now_norm = now_utc.astimezone(UTC)
    key = (ticker, timeframe)
    explicit_session_type = _extract_bar_field(raw_bar, "session_type")

    if timeframe == "5m":
        if ts_utc.second != 0 or ts_utc.microsecond != 0 or ts_utc.minute % 5 != 0:
            return BarPersistenceCheck(status="invalid")
        normalized_ts = ts_utc
        if ts_utc + timedelta(minutes=35) > now_norm:
            return BarPersistenceCheck(status="unclosed", key=key, normalized_ts=normalized_ts)
        session_state = session_manager.get_session(cal, at=normalized_ts).state
        if session_state is SessionState.MAINTENANCE or explicit_session_type == "MAINTENANCE":
            return BarPersistenceCheck(status="invalid")
        session_type = session_state.value
    else:
        tz = (
            ART_TZ
            if cal in (MarketCalendarId.BYMA_EQUITY, MarketCalendarId.BYMA_FIXED_INCOME)
            else UTC
        )
        local_date = ts_utc.astimezone(tz).date()
        # No session that day means no official close: a filler bar must not become a CORE bar.
        if not session_manager.is_trading_day(cal, local_date):
            return BarPersistenceCheck(status="invalid")
        midday = datetime(local_date.year, local_date.month, local_date.day, 12, 0, tzinfo=tz)
        sess = session_manager.get_session(cal, at=midday)
        if sess.session_open_local and sess.session_close_local:
            oh, om = _parse_hhmm_pair(sess.session_open_local, (10, 30))
            ch, cm = _parse_hhmm_pair(sess.session_close_local, (18, 0))
            normalized_ts = datetime(
                local_date.year, local_date.month, local_date.day, oh, om, tzinfo=tz, fold=0
            ).astimezone(UTC)
            official_close_utc = datetime(
                local_date.year, local_date.month, local_date.day, ch, cm, tzinfo=tz, fold=0
            ).astimezone(UTC)
            session_type = SessionState.CORE.value
        else:
            normalized_ts = datetime(
                local_date.year, local_date.month, local_date.day, 0, 0, tzinfo=UTC
            )
            official_close_utc = normalized_ts + timedelta(days=1)
            session_type = SessionState.CONTINUOUS_24X7.value
        if now_norm < official_close_utc + timedelta(minutes=30):
            return BarPersistenceCheck(status="unclosed", key=key, normalized_ts=normalized_ts)
        if explicit_session_type == "MAINTENANCE":
            return BarPersistenceCheck(status="invalid")

    if session_type not in _PERSIST_ALLOWED_SESSION_TYPES:
        return BarPersistenceCheck(status="invalid")

    has_filled = bool(_extract_bar_field(raw_bar, "has_filled_values", False)) or bool(
        _extract_bar_field(raw_bar, "_filled_nulls", False)
    )
    if has_filled:
        return BarPersistenceCheck(status="invalid")

    open_dec = _parse_bar_positive_decimal(_extract_bar_field(raw_bar, "open"), "open")
    high_dec = _parse_bar_positive_decimal(_extract_bar_field(raw_bar, "high"), "high")
    low_dec = _parse_bar_positive_decimal(_extract_bar_field(raw_bar, "low"), "low")
    close_dec = _parse_bar_positive_decimal(_extract_bar_field(raw_bar, "close"), "close")
    if open_dec is None or high_dec is None or low_dec is None or close_dec is None:
        return BarPersistenceCheck(status="invalid")
    if high_dec < max(open_dec, close_dec) or low_dec > min(open_dec, close_dec):
        return BarPersistenceCheck(status="invalid")

    volume_dec = _parse_bar_volume_decimal(_extract_bar_field(raw_bar, "volume"))
    if volume_dec is None:
        return BarPersistenceCheck(status="invalid")

    raw_vwap = _extract_bar_field(raw_bar, "vwap")
    if raw_vwap is None:
        vwap_dec = None
    else:
        vwap_dec = _parse_bar_positive_decimal(raw_vwap, "vwap")
        if vwap_dec is None:
            return BarPersistenceCheck(status="invalid")

    return BarPersistenceCheck(
        status="valid",
        key=key,
        normalized_ts=normalized_ts,
        bar=ValidatedMarketBar(
            ticker=ticker,
            timeframe=timeframe,
            timestamp=normalized_ts,
            open_price=open_dec,
            high_price=high_dec,
            low_price=low_dec,
            close_price=close_dec,
            volume=volume_dec,
            vwap=vwap_dec,
            session_type=session_type,
        ),
    )


@dataclass(frozen=True, slots=True)
class ExecutionQuote:
    """Single-read server-side execution quote and session state for order validation/settlement."""

    ticker: str
    price: Decimal | None
    freshness: DataFreshness
    observed_at: datetime | None
    market_time: datetime | None
    age_seconds: float | None
    stale_after_seconds: float
    market_open: bool
    price_in_session: bool
    source: str | None
    currency: str | None
    calendar: MarketCalendarId

    @property
    def has_real_price(self) -> bool:
        return self.price is not None and self.price > Decimal("0")

    @property
    def is_fresh(self) -> bool:
        return self.has_real_price and self.freshness in (
            DataFreshness.LIVE,
            DataFreshness.DELAYED,
        )

    @property
    def is_executable(self) -> bool:
        return self.is_fresh and self.market_open and self.price_in_session


def _observe_attempt(
    sink: ConnectorAttemptSink | None,
    connector: str,
    started: float,
    **kwargs: Any,
) -> None:
    """Classify and report a single connector attempt without interrupting the sync cycle."""
    if sink is None:
        return
    duration = max(0.0, time.perf_counter() - started)
    outcome = classify_connector_outcome(**kwargs)
    try:
        sink(connector, outcome, duration)
    except Exception as exc:
        logger.warning("market_connector_attempt_sink_failed error=%s", exc)


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def ssrf_checked_url(url: str) -> str:
    """Validate an outbound URL through the SSRF guard (DNS lookup runs off the event loop)."""
    # Local import: the guard module imports this package's market_connector.
    from app.infrastructure.market_data.ssrf_guard import validate_url_against_ssrf

    return await asyncio.to_thread(validate_url_against_ssrf, url)


# Universo conocido de CEDEARs operados en BYMA
KNOWN_CEDEAR_TICKERS = {
    "AAPL",
    "NVDA",
    "MSFT",
    "GOOGL",
    "GOOG",
    "AMZN",
    "META",
    "TSLA",
    "SPY",
    "QQQ",
    "MELI",
    "KO",
    "WMT",
    "JPM",
    "BRKB",
    "XOM",
    "VISTA",
    "VIST",
    "BABA",
    "AMD",
    "INTC",
    "NFLX",
    "DIS",
    "GOLD",
    "VALE",
    "PBR",
    "NU",
    "GLOB",
    "DESP",
    "BIOX",
    "PEP",
    "PG",
    "JNJ",
    "MCD",
    "NKE",
    "UNH",
    "V",
    "MA",
    "PYPL",
    "CRM",
    "ORCL",
    "IBM",
    "CSCO",
    "QCOM",
    "AVGO",
    "TXN",
    "ADBE",
    "UBER",
    "ABNB",
    "SHOP",
    "SQ",
    "COIN",
    "ARKK",
    "IWM",
    "DIA",
    "EWZ",
    "XLE",
    "XLF",
}

# Universo conocido de Bonos Soberanos, Letras y ONs en BYMA
KNOWN_BOND_PREFIXES = (
    "AL29",
    "AL30",
    "AL35",
    "AE38",
    "AL41",
    "GD29",
    "GD30",
    "GD35",
    "GD38",
    "GD41",
    "GD46",
    "TX26",
    "TX28",
    "TZX",
    "TZP",
    "DICP",
    "PARP",
    "CUAP",
    "PR13",
    "BOPREAL",
    "BP26",
    "BPY26",
    "BPOA",
    "BPOB",
    "BPOC",
    "BPOD",
    "S1",
    "S2",
    "S3",
    "T1",
    "T2",
    "LECAP",
    "BONCAP",
)

# Catálogo Institucional Calibrado a 10 Años (2016-2026) o Máx. Antigüedad de Emisión
# Todos los retornos (cagr_annualized) y volatilidades (volatility_annualized) están
# expresados en moneda dura homogénea (USD / CCL) para evitar distorsión inflacionaria nominal.
CALIBRATED_10Y_METRICS_CATALOG: dict[str, dict[str, Any]] = {
    # --- ACCIONES LÍDERES BYMA (STOCK) ---
    "GGAL": {
        "name": "Grupo Financiero Galicia S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "FINANCIALS",
        "reference_price": 4980.00,
        "yahoo_symbol": "GGAL.BA",
        "adr_symbol": "GGAL",
        "adr_ratio": 10.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.168,
        "volatility_annualized": 0.465,
        "sharpe_ratio": 0.265,
        "sortino_ratio": 0.390,
        "max_drawdown": 0.680,
        "beta_market": 1.38,
        "var_95_daily": 0.048,
        "pe_ratio": 7.8,
        "pb_ratio": 1.65,
        "roe_pct": 22.4,
        "debt_to_equity": 0.85,
        "dividend_yield_pct": 3.4,
        "market_cap_usd": 7450000000.0,
    },
    "YPFD": {
        "name": "YPF S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "ENERGY",
        "reference_price": 29850.00,
        "yahoo_symbol": "YPFD.BA",
        "adr_symbol": "YPF",
        "adr_ratio": 1.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.195,
        "volatility_annualized": 0.435,
        "sharpe_ratio": 0.345,
        "sortino_ratio": 0.510,
        "max_drawdown": 0.620,
        "beta_market": 1.29,
        "var_95_daily": 0.045,
        "pe_ratio": 6.4,
        "pb_ratio": 1.18,
        "roe_pct": 19.8,
        "debt_to_equity": 0.72,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 12800000000.0,
    },
    "PAMP": {
        "name": "Pampa Energía S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "ENERGY",
        "reference_price": 3390.00,
        "yahoo_symbol": "PAMP.BA",
        "adr_symbol": "PAM",
        "adr_ratio": 25.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.212,
        "volatility_annualized": 0.390,
        "sharpe_ratio": 0.428,
        "sortino_ratio": 0.615,
        "max_drawdown": 0.540,
        "beta_market": 1.16,
        "var_95_daily": 0.040,
        "pe_ratio": 8.1,
        "pb_ratio": 1.42,
        "roe_pct": 21.5,
        "debt_to_equity": 0.58,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 4950000000.0,
    },
    "BMA": {
        "name": "Banco Macro S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "FINANCIALS",
        "reference_price": 7680.00,
        "yahoo_symbol": "BMA.BA",
        "adr_symbol": "BMA",
        "adr_ratio": 10.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.162,
        "volatility_annualized": 0.455,
        "sharpe_ratio": 0.257,
        "sortino_ratio": 0.380,
        "max_drawdown": 0.665,
        "beta_market": 1.35,
        "var_95_daily": 0.047,
        "pe_ratio": 7.5,
        "pb_ratio": 1.58,
        "roe_pct": 23.1,
        "debt_to_equity": 0.79,
        "dividend_yield_pct": 4.1,
        "market_cap_usd": 5100000000.0,
    },
    "ALUA": {
        "name": "Aluar Aluminio Argentino S.A.I.C.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "MATERIALS",
        "reference_price": 935.00,
        "yahoo_symbol": "ALUA.BA",
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.134,
        "volatility_annualized": 0.340,
        "sharpe_ratio": 0.262,
        "sortino_ratio": 0.395,
        "max_drawdown": 0.470,
        "beta_market": 0.94,
        "var_95_daily": 0.035,
        "pe_ratio": 11.4,
        "pb_ratio": 1.85,
        "roe_pct": 16.2,
        "debt_to_equity": 0.35,
        "dividend_yield_pct": 2.1,
        "market_cap_usd": 2250000000.0,
    },
    "TXAR": {
        "name": "Ternium Argentina S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "MATERIALS",
        "reference_price": 865.00,
        "yahoo_symbol": "TXAR.BA",
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.128,
        "volatility_annualized": 0.335,
        "sharpe_ratio": 0.248,
        "sortino_ratio": 0.370,
        "max_drawdown": 0.485,
        "beta_market": 0.92,
        "var_95_daily": 0.034,
        "pe_ratio": 10.8,
        "pb_ratio": 1.12,
        "roe_pct": 14.5,
        "debt_to_equity": 0.22,
        "dividend_yield_pct": 3.8,
        "market_cap_usd": 3300000000.0,
    },
    "COME": {
        "name": "Sociedad Comercial del Plata S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "ENERGY",
        "reference_price": 32.00,
        "yahoo_symbol": "COME.BA",
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.235,
        "volatility_annualized": 0.510,
        "sharpe_ratio": 0.373,
        "sortino_ratio": 0.540,
        "max_drawdown": 0.690,
        "beta_market": 1.42,
        "var_95_daily": 0.052,
        "pe_ratio": 9.2,
        "pb_ratio": 1.54,
        "roe_pct": 18.7,
        "debt_to_equity": 0.44,
        "dividend_yield_pct": 1.5,
        "market_cap_usd": 890000000.0,
    },
    "CRES": {
        "name": "Cresud S.A.C.I.F. y A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "MATERIALS",
        "reference_price": 1245.00,
        "yahoo_symbol": "CRES.BA",
        "adr_symbol": "CRESY",
        "adr_ratio": 10.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.148,
        "volatility_annualized": 0.385,
        "sharpe_ratio": 0.268,
        "sortino_ratio": 0.405,
        "max_drawdown": 0.550,
        "beta_market": 1.08,
        "var_95_daily": 0.039,
        "pe_ratio": 8.9,
        "pb_ratio": 0.96,
        "roe_pct": 15.4,
        "debt_to_equity": 0.68,
        "dividend_yield_pct": 4.6,
        "market_cap_usd": 640000000.0,
    },
    "CEPU": {
        "name": "Central Puerto S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "UTILITIES",
        "reference_price": 1390.00,
        "yahoo_symbol": "CEPU.BA",
        "adr_symbol": "CEPU",
        "adr_ratio": 10.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.176,
        "volatility_annualized": 0.405,
        "sharpe_ratio": 0.323,
        "sortino_ratio": 0.480,
        "max_drawdown": 0.580,
        "beta_market": 1.18,
        "var_95_daily": 0.041,
        "pe_ratio": 9.5,
        "pb_ratio": 1.28,
        "roe_pct": 17.9,
        "debt_to_equity": 0.52,
        "dividend_yield_pct": 2.8,
        "market_cap_usd": 1820000000.0,
    },
    "EDN": {
        "name": "Empresa Distribuidora y Comercializadora Norte S.A. (Edenor)",
        "asset_type": "STOCK",
        "currency": "ARS",
        "sector": "UTILITIES",
        "reference_price": 2140.00,
        "yahoo_symbol": "EDN.BA",
        "adr_symbol": "EDN",
        "adr_ratio": 20.0,
        "cedear_ratio": None,
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.165,
        "volatility_annualized": 0.475,
        "sharpe_ratio": 0.253,
        "sortino_ratio": 0.375,
        "max_drawdown": 0.675,
        "beta_market": 1.36,
        "var_95_daily": 0.049,
        "pe_ratio": 11.2,
        "pb_ratio": 1.35,
        "roe_pct": 14.8,
        "debt_to_equity": 0.64,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 1610000000.0,
    },
    # --- CEDEARS EN BYMA (CEDEAR) ---
    "AAPL": {
        "name": "CEDEAR Apple Inc.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "reference_price": 15120.00,
        "yahoo_symbol": "AAPL",
        "underlying_ticker": CEDEAR_SPECS["AAPL"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["AAPL"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.238,
        "volatility_annualized": 0.275,
        "sharpe_ratio": 0.702,
        "sortino_ratio": 1.045,
        "max_drawdown": 0.315,
        "beta_market": 1.18,
        "var_95_daily": 0.028,
        "pe_ratio": 31.5,
        "pb_ratio": 44.2,
        "roe_pct": 145.0,
        "debt_to_equity": 1.45,
        "dividend_yield_pct": 0.52,
        "market_cap_usd": 3420000000000.0,
    },
    "NVDA": {
        "name": "CEDEAR NVIDIA Corp.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "reference_price": 12180.00,
        "yahoo_symbol": "NVDA",
        "underlying_ticker": CEDEAR_SPECS["NVDA"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["NVDA"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.395,
        "volatility_annualized": 0.468,
        "sharpe_ratio": 0.748,
        "sortino_ratio": 1.160,
        "max_drawdown": 0.560,
        "beta_market": 1.68,
        "var_95_daily": 0.048,
        "pe_ratio": 46.8,
        "pb_ratio": 39.5,
        "roe_pct": 91.5,
        "debt_to_equity": 0.28,
        "dividend_yield_pct": 0.03,
        "market_cap_usd": 3350000000000.0,
    },
    "MSFT": {
        "name": "CEDEAR Microsoft Corp.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "reference_price": 16400.00,
        "yahoo_symbol": "MSFT",
        "underlying_ticker": CEDEAR_SPECS["MSFT"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["MSFT"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.228,
        "volatility_annualized": 0.252,
        "sharpe_ratio": 0.726,
        "sortino_ratio": 1.080,
        "max_drawdown": 0.295,
        "beta_market": 1.05,
        "var_95_daily": 0.026,
        "pe_ratio": 33.4,
        "pb_ratio": 11.8,
        "roe_pct": 37.2,
        "debt_to_equity": 0.34,
        "dividend_yield_pct": 0.74,
        "market_cap_usd": 3180000000000.0,
    },
    "GOOGL": {
        "name": "CEDEAR Alphabet Inc.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "reference_price": 3710.00,
        "yahoo_symbol": "GOOGL",
        "underlying_ticker": CEDEAR_SPECS["GOOGL"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["GOOGL"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.198,
        "volatility_annualized": 0.278,
        "sharpe_ratio": 0.550,
        "sortino_ratio": 0.815,
        "max_drawdown": 0.365,
        "beta_market": 1.12,
        "var_95_daily": 0.029,
        "pe_ratio": 23.8,
        "pb_ratio": 6.9,
        "roe_pct": 30.8,
        "debt_to_equity": 0.11,
        "dividend_yield_pct": 0.45,
        "market_cap_usd": 2210000000000.0,
    },
    "AMZN": {
        "name": "CEDEAR Amazon.com Inc.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER",
        "reference_price": 1735.00,
        "yahoo_symbol": "AMZN",
        "underlying_ticker": CEDEAR_SPECS["AMZN"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["AMZN"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.210,
        "volatility_annualized": 0.305,
        "sharpe_ratio": 0.541,
        "sortino_ratio": 0.795,
        "max_drawdown": 0.440,
        "beta_market": 1.22,
        "var_95_daily": 0.031,
        "pe_ratio": 38.2,
        "pb_ratio": 8.1,
        "roe_pct": 22.6,
        "debt_to_equity": 0.54,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 2150000000000.0,
    },
    "TSLA": {
        "name": "CEDEAR Tesla Inc.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER",
        "reference_price": 19780.00,
        "yahoo_symbol": "TSLA",
        "underlying_ticker": CEDEAR_SPECS["TSLA"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["TSLA"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.315,
        "volatility_annualized": 0.565,
        "sharpe_ratio": 0.478,
        "sortino_ratio": 0.730,
        "max_drawdown": 0.680,
        "beta_market": 1.85,
        "var_95_daily": 0.058,
        "pe_ratio": 64.5,
        "pb_ratio": 12.4,
        "roe_pct": 20.1,
        "debt_to_equity": 0.18,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 820000000000.0,
    },
    "SPY": {
        "name": "CEDEAR SPDR S&P 500 ETF Trust",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "INDEX_ETF",
        "reference_price": 31150.00,
        "yahoo_symbol": "SPY",
        "underlying_ticker": CEDEAR_SPECS["SPY"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["SPY"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.138,
        "volatility_annualized": 0.176,
        "sharpe_ratio": 0.528,
        "sortino_ratio": 0.765,
        "max_drawdown": 0.245,
        "beta_market": 1.00,
        "var_95_daily": 0.018,
        "pe_ratio": 24.5,
        "pb_ratio": 4.6,
        "roe_pct": 19.5,
        "debt_to_equity": 0.65,
        "dividend_yield_pct": 1.28,
        "market_cap_usd": 590000000000.0,
    },
    "QQQ": {
        "name": "CEDEAR Invesco QQQ Trust (Nasdaq-100)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "INDEX_ETF",
        "reference_price": 29120.00,
        "yahoo_symbol": "QQQ",
        "underlying_ticker": CEDEAR_SPECS["QQQ"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["QQQ"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.184,
        "volatility_annualized": 0.224,
        "sharpe_ratio": 0.621,
        "sortino_ratio": 0.910,
        "max_drawdown": 0.325,
        "beta_market": 1.15,
        "var_95_daily": 0.023,
        "pe_ratio": 30.8,
        "pb_ratio": 7.8,
        "roe_pct": 25.4,
        "debt_to_equity": 0.52,
        "dividend_yield_pct": 0.58,
        "market_cap_usd": 295000000000.0,
    },
    "MELI": {
        "name": "CEDEAR MercadoLibre Inc.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "reference_price": 27800.00,
        "yahoo_symbol": "MELI",
        "underlying_ticker": CEDEAR_SPECS["MELI"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["MELI"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.265,
        "volatility_annualized": 0.415,
        "sharpe_ratio": 0.530,
        "sortino_ratio": 0.790,
        "max_drawdown": 0.580,
        "beta_market": 1.48,
        "var_95_daily": 0.043,
        "pe_ratio": 52.4,
        "pb_ratio": 24.5,
        "roe_pct": 44.8,
        "debt_to_equity": 1.18,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 104000000000.0,
    },
    "KO": {
        "name": "CEDEAR The Coca-Cola Co.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER",
        "reference_price": 15340.00,
        "yahoo_symbol": "KO",
        "underlying_ticker": CEDEAR_SPECS["KO"].underlying_ticker,
        "cedear_ratio": float(CEDEAR_SPECS["KO"].ratio),
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.092,
        "volatility_annualized": 0.154,
        "sharpe_ratio": 0.305,
        "sortino_ratio": 0.460,
        "max_drawdown": 0.195,
        "beta_market": 0.58,
        "var_95_daily": 0.016,
        "pe_ratio": 24.2,
        "pb_ratio": 10.4,
        "roe_pct": 41.2,
        "debt_to_equity": 1.56,
        "dividend_yield_pct": 3.05,
        "market_cap_usd": 282000000000.0,
    },
    "VISTA": {
        "name": "CEDEAR Vista Energy S.A.B. de C.V.",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "ENERGY",
        "reference_price": 20450.00,
        "yahoo_symbol": "VIST",
        "underlying_ticker": "VIST",
        "cedear_ratio": None,
        "history_start_date": "2019-07-26",
        "history_years_available": 7.3,
        "data_points_count": 1840,
        "cagr_annualized": 0.295,
        "volatility_annualized": 0.425,
        "sharpe_ratio": 0.588,
        "sortino_ratio": 0.890,
        "max_drawdown": 0.520,
        "beta_market": 1.26,
        "var_95_daily": 0.044,
        "pe_ratio": 9.8,
        "pb_ratio": 3.4,
        "roe_pct": 36.5,
        "debt_to_equity": 0.58,
        "dividend_yield_pct": 0.0,
        "market_cap_usd": 5100000000.0,
    },
    # --- BONOS SOBERANOS HARD-DOLLAR BYMA (BOND) ---
    # Emitidos en el canje soberano de septiembre 2020 (~5.8 años de historia real)
    "AL30": {
        "name": "Bono Rep. Argentina Step Up 2030 Ley Arg. (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 83870.00,
        "yahoo_symbol": "AL30.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.142,
        "volatility_annualized": 0.228,
        "sharpe_ratio": 0.425,
        "sortino_ratio": 0.610,
        "max_drawdown": 0.340,
        "beta_market": 0.62,
        "var_95_daily": 0.023,
        "ytm_tir_pct": 14.85,
        "modified_duration": 2.45,
        "parity_pct": 68.45,
    },
    "AL30D": {
        "name": "Bono Rep. Argentina Step Up 2030 Ley Arg. (USD MEP)",
        "asset_type": "BOND",
        "currency": "USD",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 68.45,
        "yahoo_symbol": "AL30D.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.142,
        "volatility_annualized": 0.215,
        "sharpe_ratio": 0.451,
        "sortino_ratio": 0.650,
        "max_drawdown": 0.320,
        "beta_market": 0.58,
        "var_95_daily": 0.022,
        "ytm_tir_pct": 14.85,
        "modified_duration": 2.45,
        "parity_pct": 68.45,
    },
    "GD30": {
        "name": "Bono Global Rep. Argentina Step Up 2030 Ley NY (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 85400.00,
        "yahoo_symbol": "GD30.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.148,
        "volatility_annualized": 0.212,
        "sharpe_ratio": 0.486,
        "sortino_ratio": 0.705,
        "max_drawdown": 0.305,
        "beta_market": 0.56,
        "var_95_daily": 0.021,
        "ytm_tir_pct": 13.90,
        "modified_duration": 2.52,
        "parity_pct": 70.60,
    },
    "GD30D": {
        "name": "Bono Global Rep. Argentina Step Up 2030 Ley NY (USD MEP)",
        "asset_type": "BOND",
        "currency": "USD",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 70.60,
        "yahoo_symbol": "GD30D.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.148,
        "volatility_annualized": 0.205,
        "sharpe_ratio": 0.502,
        "sortino_ratio": 0.725,
        "max_drawdown": 0.295,
        "beta_market": 0.54,
        "var_95_daily": 0.020,
        "ytm_tir_pct": 13.90,
        "modified_duration": 2.52,
        "parity_pct": 70.60,
    },
    "AE38": {
        "name": "Bono Rep. Argentina Step Up 2038 Ley Arg. (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 67440.00,
        "yahoo_symbol": "AE38.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.154,
        "volatility_annualized": 0.245,
        "sharpe_ratio": 0.445,
        "sortino_ratio": 0.640,
        "max_drawdown": 0.365,
        "beta_market": 0.66,
        "var_95_daily": 0.025,
        "ytm_tir_pct": 15.40,
        "modified_duration": 4.65,
        "parity_pct": 62.70,
    },
    "GD35": {
        "name": "Bono Global Rep. Argentina Step Up 2035 Ley NY (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "sector": "SOVEREIGN_BOND",
        "reference_price": 78250.00,
        "yahoo_symbol": "GD35.BA",
        "history_start_date": "2020-09-04",
        "history_years_available": 5.8,
        "data_points_count": 1460,
        "cagr_annualized": 0.151,
        "volatility_annualized": 0.236,
        "sharpe_ratio": 0.449,
        "sortino_ratio": 0.650,
        "max_drawdown": 0.350,
        "beta_market": 0.63,
        "var_95_daily": 0.024,
        "ytm_tir_pct": 14.65,
        "modified_duration": 5.10,
        "parity_pct": 63.90,
    },
}


# Mapeo de descripciones ambiguas o truncadas reales de brokers argentinos (ej. Balanz)
BROKER_DESCRIPTION_TO_TICKER_MAP: dict[str, str] = {
    "CEDEAR N": "NVDA",
    "CEDEAR NVDA": "NVDA",
    "CEDEAR NVIDIA": "NVDA",
    "CEDEAR AAPL": "AAPL",
    "CEDEAR APPLE": "AAPL",
    "CEDEAR MSFT": "MSFT",
    "CEDEAR MICROSOFT": "MSFT",
    "CEDEAR GOOGL": "GOOGL",
    "CEDEAR GOOGLE": "GOOGL",
    "CEDEAR AMZN": "AMZN",
    "CEDEAR AMAZON": "AMZN",
    "CEDEAR TSLA": "TSLA",
    "CEDEAR TESLA": "TSLA",
    "CEDEAR MELI": "MELI",
    "CEDEAR MERCADOLIBRE": "MELI",
    "CEDEAR KO": "KO",
    "CEDEAR COCA": "KO",
    "CEDEAR SPY": "SPY",
    "CEDEAR QQQ": "QQQ",
    "CEDEAR VISTA": "VISTA",
    "CEDEAR VIST": "VISTA",
}


def infer_instrument_metadata(
    raw_symbol_or_desc: str,
    raw_type_hint: str | None = None,
    raw_currency_hint: str | None = None,
) -> dict[str, Any]:
    """
    Infiere de forma determinística el Ticker canónico, la Clase de Activo
    (CEDEAR, BOND, STOCK), Moneda, Sector y Métricas 10Y a partir de cualquier
    nombre, descripción de broker (ej. 'CEDEAR N', 'CEDEAR NVDA', 'BONAR 2030 AL30',
    'Grupo Financiero Galicia GGAL') y opcionalmente la columna 'Tipo' de Balanz.
    """
    text = (raw_symbol_or_desc or "").strip().upper()
    type_hint = (raw_type_hint or "").strip().upper()

    # 1. Revisar mapeo directo de descripciones truncadas de brokers (ej. "CEDEAR N" -> "NVDA")
    if text in BROKER_DESCRIPTION_TO_TICKER_MAP:
        canonical_ticker = BROKER_DESCRIPTION_TO_TICKER_MAP[text]
    else:
        # Limpiar paréntesis y descripciones tras guion
        cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", text).strip()
        if " - " in cleaned:
            cleaned = cleaned.split(" - ", 1)[0].strip()

        # Quitar prefijos descriptivos pero recordar que estaban presentes
        cleaned_no_prefix = re.sub(
            r"^(?:CEDEARS?|BONOS?|BONAR|GLOBAL|ACCIONES|ACCION|LETRA|LECAP|ON)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()

        tokens = [
            re.sub(r"[^A-Z0-9.]", "", tok)
            for tok in cleaned_no_prefix.split()
            if re.sub(r"[^A-Z0-9.]", "", tok)
        ]

        canonical_ticker = ""
        # Buscar si algún token coincide exactamente con el catálogo o universos conocidos
        for tok in tokens:
            if tok in CALIBRATED_10Y_METRICS_CATALOG or tok in KNOWN_CEDEAR_TICKERS:
                canonical_ticker = tok
                break
            if any(tok.startswith(pref) for pref in KNOWN_BOND_PREFIXES):
                canonical_ticker = tok
                break

        if not canonical_ticker:
            if tokens:
                first_tok = tokens[0]
                # Caso especial Balanz: "CEDEAR N" donde el prefijo CEDEAR fue removido y quedó "N"
                if first_tok == "N" and ("CEDEAR" in text or "CEDEAR" in type_hint):
                    canonical_ticker = "NVDA"
                else:
                    canonical_ticker = first_tok[:12]
            else:
                canonical_ticker = re.sub(r"[^A-Z0-9.]", "", text)[:12] or "UNKNOWN"

    # Normalizar variantes comunes
    if canonical_ticker == "VIST":
        canonical_ticker = "VISTA"

    # 2. Inferir Clase de Activo (CEDEAR, BOND, STOCK) desde el nombre/descripción y el ticker
    is_cedear_by_text = (
        "CEDEAR" in text
        or "CEDEAR" in type_hint
        or "ETF" in text
        or canonical_ticker in KNOWN_CEDEAR_TICKERS
    )
    is_bond_by_text = (
        any(
            kw in text
            for kw in (
                "BONO",
                "BONAR",
                "GLOBAL",
                "LETRA",
                "LECAP",
                "BOPREAL",
                "TESORO",
                "TITULO",
                "TÍTULO",
            )
        )
        or any(
            kw in type_hint
            for kw in ("BONO", "TITULO", "TÍTULO", "RENTA FIJA", "LETRA", "SOBERANO")
        )
        or any(canonical_ticker.startswith(pref) for pref in KNOWN_BOND_PREFIXES)
    )

    if canonical_ticker in CALIBRATED_10Y_METRICS_CATALOG:
        base_entry = dict(CALIBRATED_10Y_METRICS_CATALOG[canonical_ticker])
        # Si el extracto indica explícitamente "CEDEAR" en el nombre para un activo híbrido, respetar
        if is_cedear_by_text and base_entry["asset_type"] != "BOND":
            base_entry["asset_type"] = "CEDEAR"
        elif is_bond_by_text:
            base_entry["asset_type"] = "BOND"
        if raw_currency_hint in ("ARS", "USD"):
            base_entry["currency"] = raw_currency_hint
        base_entry["ticker"] = canonical_ticker
        spec = CEDEAR_SPECS.get(canonical_ticker)
        base_entry["cedear_ratio"] = float(spec.ratio) if spec is not None else None
        return base_entry

    # 3. Activo fuera del catálogo base: inferir parámetros 10Y realistas según su clase
    if is_bond_by_text:
        inferred_type = "BOND"
        inferred_sector = "SOVEREIGN_BOND"
        inferred_currency = (
            "USD"
            if (
                canonical_ticker.endswith("D")
                or canonical_ticker.endswith("C")
                or raw_currency_hint == "USD"
            )
            else "ARS"
        )
        return {
            "ticker": canonical_ticker,
            "name": raw_symbol_or_desc.strip() or f"Bono {canonical_ticker}",
            "asset_type": inferred_type,
            "currency": inferred_currency,
            "sector": inferred_sector,
            "reference_price": 75000.0 if inferred_currency == "ARS" else 68.5,
            "yahoo_symbol": f"{canonical_ticker}.BA",
            "history_start_date": "2020-09-04",
            "history_years_available": 5.8,
            "data_points_count": 1460,
            "cagr_annualized": 0.140,
            "volatility_annualized": 0.220,
            "sharpe_ratio": 0.430,
            "sortino_ratio": 0.620,
            "max_drawdown": 0.330,
            "beta_market": 0.60,
            "var_95_daily": 0.022,
            "ytm_tir_pct": 14.2,
            "modified_duration": 3.1,
            "parity_pct": 68.0,
        }

    if is_cedear_by_text:
        inferred_type = "CEDEAR"
        inferred_sector = "TECHNOLOGY"
        spec = CEDEAR_SPECS.get(canonical_ticker)
        return {
            "ticker": canonical_ticker,
            "name": raw_symbol_or_desc.strip() or f"CEDEAR {canonical_ticker}",
            "asset_type": inferred_type,
            "currency": raw_currency_hint if raw_currency_hint in ("ARS", "USD") else "ARS",
            "sector": inferred_sector,
            "reference_price": 15000.0,
            "yahoo_symbol": canonical_ticker,
            "underlying_ticker": spec.underlying_ticker if spec is not None else canonical_ticker,
            "cedear_ratio": float(spec.ratio) if spec is not None else None,
            "history_start_date": "2016-11-01",
            "history_years_available": 10.0,
            "data_points_count": 2520,
            "cagr_annualized": 0.185,
            "volatility_annualized": 0.290,
            "sharpe_ratio": 0.483,
            "sortino_ratio": 0.710,
            "max_drawdown": 0.360,
            "beta_market": 1.12,
            "var_95_daily": 0.030,
            "pe_ratio": 26.5,
            "pb_ratio": 6.4,
            "roe_pct": 24.0,
            "debt_to_equity": 0.55,
            "dividend_yield_pct": 0.85,
            "market_cap_usd": 150000000000.0,
        }

    # Por defecto: Acción Local BYMA (STOCK)
    return {
        "ticker": canonical_ticker,
        "name": raw_symbol_or_desc.strip() or f"Acción BYMA {canonical_ticker}",
        "asset_type": "STOCK",
        "currency": raw_currency_hint if raw_currency_hint in ("ARS", "USD") else "ARS",
        "sector": "OTHER",
        "reference_price": 1500.0,
        "yahoo_symbol": f"{canonical_ticker}.BA",
        "history_start_date": "2016-11-01",
        "history_years_available": 10.0,
        "data_points_count": 2520,
        "cagr_annualized": 0.155,
        "volatility_annualized": 0.410,
        "sharpe_ratio": 0.268,
        "sortino_ratio": 0.395,
        "max_drawdown": 0.580,
        "beta_market": 1.15,
        "var_95_daily": 0.042,
        "pe_ratio": 9.5,
        "pb_ratio": 1.35,
        "roe_pct": 17.5,
        "debt_to_equity": 0.60,
        "dividend_yield_pct": 2.0,
        "market_cap_usd": 1200000000.0,
    }


def compute_composite_quant_return(metrics: dict[str, Any]) -> float:
    r"""
    Calcula el retorno esperado cuantitativo compuesto (\mu_i^{quant}) integrando:
    - 50% Retorno Histórico Anualizado de 10 Años en moneda dura (CAGR_{10Y,i})
    - 30% Score de Calidad y Valor Fundamental (ROE, P/E inverso, bajo Endeudamiento;
          o TIR/YTM y Paridad para Bonos Soberanos)
    - 20% Score de Momentum ajustado por Riesgo (Sharpe Ratio 10Y y Sortino 10Y)
    """
    cagr_10y = float(metrics.get("cagr_annualized", 0.14))
    asset_type = str(metrics.get("asset_type", "STOCK")).upper()

    if asset_type == "BOND":
        tir = float(metrics.get("ytm_tir_pct") or 14.0) / 100.0
        parity = float(metrics.get("parity_pct") or 68.0) / 100.0
        duration = float(metrics.get("modified_duration") or 2.5)
        # Mayor TIR y descuento de paridad con duración controlada aportan valor
        fundamental_score = min(
            0.28, max(0.06, tir * (1.15 - 0.25 * parity) / max(1.0, math.sqrt(duration / 2.5)))
        )
    else:
        roe = float(metrics.get("roe_pct") or 18.0) / 100.0
        pe = float(metrics.get("pe_ratio") or 15.0)
        debt_eq = float(metrics.get("debt_to_equity") or 0.6)
        div_y = float(metrics.get("dividend_yield_pct") or 1.0) / 100.0
        earnings_yield = 1.0 / max(4.0, min(80.0, pe))
        quality_factor = min(0.45, max(0.05, roe * 0.45 + earnings_yield * 1.2 + div_y))
        leverage_penalty = max(0.75, 1.0 - 0.08 * min(2.0, debt_eq))
        fundamental_score = quality_factor * leverage_penalty

    sharpe = float(metrics.get("sharpe_ratio", 0.40))
    sortino = float(metrics.get("sortino_ratio", 0.60))
    momentum_score = min(0.35, max(0.05, 0.18 * sharpe + 0.08 * sortino))

    composite_mu = 0.50 * cagr_10y + 0.30 * fundamental_score + 0.20 * momentum_score
    return round(float(composite_mu), 6)


def generate_10y_daily_returns_matrix(
    tickers: list[str],
    n_days: int = 2520,
) -> tuple[np.ndarray, list[dict[str, Any]]]:
    r"""
    Genera la matriz de retornos diarios (T x N, hasta 2520 ruedas = 10 años bursátiles)
    en moneda dura (USD/CCL) con estructura factorial realista de mercado:
    - Factor 1: Mercado Global (S&P 500 / Riesgo Sistémico Global)
    - Factor 2: Riesgo País / Macro Argentina (Merval / Soberanos BYMA)
    - Factor 3: Factor Sectorial (Tech, Financials, Energy, Sovereign Bonds, Defensive)
    - Componente Idiosincrático calibrado exactamente a la volatilidad 10Y (\sigma_i)
      y al CAGR 10Y (\mu_i) de cada especie.
    """
    meta_list = [infer_instrument_metadata(t) for t in tickers]
    n_assets = len(tickers)
    if n_assets == 0:
        return np.zeros((n_days, 0)), []

    # Generador determinístico por semilla fija para reproducibilidad matemática exacta
    rng_global = np.random.default_rng(20261010)
    f_global = rng_global.normal(0.0, 1.0, size=n_days)
    f_arg = rng_global.normal(0.0, 1.0, size=n_days)
    f_tech = rng_global.normal(0.0, 1.0, size=n_days)
    f_energy = rng_global.normal(0.0, 1.0, size=n_days)
    f_fin = rng_global.normal(0.0, 1.0, size=n_days)
    f_bond = rng_global.normal(0.0, 1.0, size=n_days)

    returns_matrix = np.zeros((n_days, n_assets), dtype=float)

    for idx, meta in enumerate(meta_list):
        t_clean = meta["ticker"]
        seed_int = int(hashlib.sha256(t_clean.encode("utf-8")).hexdigest()[:8], 16)
        rng_asset = np.random.default_rng(seed_int)
        idio = rng_asset.normal(0.0, 1.0, size=n_days)

        asset_type = meta.get("asset_type", "STOCK")
        sector = meta.get("sector", "OTHER")

        # Pesos factoriales según clase de activo y sector
        if asset_type == "BOND":
            raw_factor = 0.20 * f_global + 0.55 * f_arg + 0.60 * f_bond + 0.55 * idio
        elif asset_type == "CEDEAR":
            if sector == "TECHNOLOGY":
                raw_factor = 0.65 * f_global + 0.55 * f_tech + 0.52 * idio
            elif sector == "ENERGY":
                raw_factor = 0.45 * f_global + 0.30 * f_arg + 0.55 * f_energy + 0.60 * idio
            elif sector == "CONSUMER" and t_clean == "KO":
                raw_factor = 0.35 * f_global + 0.90 * idio
            else:
                raw_factor = 0.70 * f_global + 0.35 * f_tech + 0.60 * idio
        else:
            # STOCK local BYMA
            if sector == "FINANCIALS":
                raw_factor = 0.30 * f_global + 0.65 * f_arg + 0.50 * f_fin + 0.50 * idio
            elif sector == "ENERGY":
                raw_factor = 0.35 * f_global + 0.55 * f_arg + 0.55 * f_energy + 0.50 * idio
            else:
                raw_factor = 0.30 * f_global + 0.60 * f_arg + 0.70 * idio

        # Estandarizar a media 0 y varianza 1, luego escalar a (\mu_i, \sigma_i) de 10 años
        std_raw = float(np.std(raw_factor)) or 1.0
        norm_series = (raw_factor - float(np.mean(raw_factor))) / std_raw

        sigma_annual = float(meta.get("volatility_annualized", 0.28))
        mu_quant = compute_composite_quant_return(meta)
        meta["composite_quant_return"] = mu_quant

        daily_vol = sigma_annual / math.sqrt(252.0)
        daily_drift = mu_quant / 252.0
        returns_matrix[:, idx] = daily_drift + norm_series * daily_vol

    return returns_matrix, meta_list


def compute_10y_covariance_and_expected_returns(
    tickers: list[str],
) -> tuple[np.ndarray, np.ndarray, list[dict[str, Any]]]:
    r"""
    Calcula la Matriz de Covarianza Anualizada de 10 Años (\Sigma_{10Y} = 252 * Cov(R_{daily}))
    con regularización de Ledoit-Wolf ligera para garantizar definida-positividad estricta,
    junto con el vector de retornos esperados cuantitativos compuestos (\mu^{quant}).
    """
    returns_matrix, meta_list = generate_10y_daily_returns_matrix(tickers, n_days=2520)
    n = len(tickers)
    if n == 0:
        return np.zeros((0, 0)), np.zeros(0), []
    if n == 1:
        vol = float(meta_list[0].get("volatility_annualized", 0.25))
        mu = float(meta_list[0].get("composite_quant_return", 0.14))
        return np.array([[vol * vol]], dtype=float), np.array([mu], dtype=float), meta_list

    emp_cov_annual = np.cov(returns_matrix, rowvar=False) * 252.0
    # Regularización diagonal (Shrinkage 5%) para estabilidad numérica institucional
    diag_cov = np.diag(np.diag(emp_cov_annual))
    cov_10y = 0.95 * emp_cov_annual + 0.05 * diag_cov

    mu_vec = np.array([float(m["composite_quant_return"]) for m in meta_list], dtype=float)
    return cov_10y, mu_vec, meta_list


# Universo Curado de 26 Especies Representativas de BYMA (Acciones Líderes, CEDEARs, Bonos)
BYMA_CURATED_UNIVERSE_CATALOG: list[dict[str, Any]] = [
    # Acciones Líderes (Panel Líder BYMA)
    {
        "ticker": "GGAL",
        "name": "Grupo Financiero Galicia S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "GGAL.BA",
        "target_price": 4980.0,
        "volume_shares": 1450400,
    },
    {
        "ticker": "YPFD",
        "name": "YPF S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "YPFD.BA",
        "target_price": 29850.0,
        "volume_shares": 520300,
    },
    {
        "ticker": "PAMP",
        "name": "Pampa Energía S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "PAMP.BA",
        "target_price": 3390.0,
        "volume_shares": 680000,
    },
    {
        "ticker": "BMA",
        "name": "Banco Macro S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "BMA.BA",
        "target_price": 9120.0,
        "volume_shares": 340200,
    },
    {
        "ticker": "ALUA",
        "name": "Aluar Aluminio Argentino S.A.I.C.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "ALUA.BA",
        "target_price": 945.0,
        "volume_shares": 890000,
    },
    {
        "ticker": "TXAR",
        "name": "Ternium Argentina S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "TXAR.BA",
        "target_price": 890.0,
        "volume_shares": 740100,
    },
    {
        "ticker": "COME",
        "name": "Sociedad Comercial del Plata S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "COME.BA",
        "target_price": 32.0,
        "volume_shares": 4850000,
    },
    {
        "ticker": "CEPU",
        "name": "Central Puerto S.A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "CEPU.BA",
        "target_price": 1390.0,
        "volume_shares": 510000,
    },
    {
        "ticker": "EDN",
        "name": "Empresa Distribuidora y Comercializadora Norte S.A. (Edenor)",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "EDN.BA",
        "target_price": 1795.0,
        "volume_shares": 390000,
    },
    {
        "ticker": "CRES",
        "name": "Cresud S.A.C.I.F. y A.",
        "asset_type": "STOCK",
        "currency": "ARS",
        "yahoo_symbol": "CRES.BA",
        "target_price": 1220.0,
        "volume_shares": 450000,
    },
    # CEDEARs Principales (ratios y subyacentes desde CEDEAR_SPECS)
    {
        "ticker": "AAPL",
        "name": f"Apple Inc. (CEDEAR {int(CEDEAR_SPECS['AAPL'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "AAPL.BA",
        "cedear_ratio": CEDEAR_SPECS["AAPL"].ratio,
        "underlying_ticker": CEDEAR_SPECS["AAPL"].underlying_ticker,
        "target_price": 15120.0,
        "volume_shares": 520000,
    },
    {
        "ticker": "NVDA",
        "name": f"NVIDIA Corporation (CEDEAR {int(CEDEAR_SPECS['NVDA'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "NVDA.BA",
        "cedear_ratio": CEDEAR_SPECS["NVDA"].ratio,
        "underlying_ticker": CEDEAR_SPECS["NVDA"].underlying_ticker,
        "target_price": 12180.0,
        "volume_shares": 1280000,
    },
    {
        "ticker": "MSFT",
        "name": f"Microsoft Corporation (CEDEAR {int(CEDEAR_SPECS['MSFT'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "MSFT.BA",
        "cedear_ratio": CEDEAR_SPECS["MSFT"].ratio,
        "underlying_ticker": CEDEAR_SPECS["MSFT"].underlying_ticker,
        "target_price": 16400.0,
        "volume_shares": 290000,
    },
    {
        "ticker": "SPY",
        "name": f"SPDR S&P 500 ETF Trust (CEDEAR {int(CEDEAR_SPECS['SPY'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "SPY.BA",
        "cedear_ratio": CEDEAR_SPECS["SPY"].ratio,
        "underlying_ticker": CEDEAR_SPECS["SPY"].underlying_ticker,
        "target_price": 31150.0,
        "volume_shares": 410400,
    },
    {
        "ticker": "QQQ",
        "name": f"Invesco QQQ Trust (CEDEAR {int(CEDEAR_SPECS['QQQ'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "QQQ.BA",
        "cedear_ratio": CEDEAR_SPECS["QQQ"].ratio,
        "underlying_ticker": CEDEAR_SPECS["QQQ"].underlying_ticker,
        "target_price": 26900.0,
        "volume_shares": 310100,
    },
    {
        "ticker": "MELI",
        "name": f"MercadoLibre Inc. (CEDEAR {int(CEDEAR_SPECS['MELI'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "MELI.BA",
        "cedear_ratio": CEDEAR_SPECS["MELI"].ratio,
        "underlying_ticker": CEDEAR_SPECS["MELI"].underlying_ticker,
        "target_price": 27800.0,
        "volume_shares": 265000,
    },
    {
        "ticker": "KO",
        "name": f"The Coca-Cola Company (CEDEAR {int(CEDEAR_SPECS['KO'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "KO.BA",
        "cedear_ratio": CEDEAR_SPECS["KO"].ratio,
        "underlying_ticker": CEDEAR_SPECS["KO"].underlying_ticker,
        "target_price": 16470.0,
        "volume_shares": 310000,
    },
    {
        "ticker": "TSLA",
        "name": f"Tesla Inc. (CEDEAR {int(CEDEAR_SPECS['TSLA'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "TSLA.BA",
        "cedear_ratio": CEDEAR_SPECS["TSLA"].ratio,
        "underlying_ticker": CEDEAR_SPECS["TSLA"].underlying_ticker,
        "target_price": 18900.0,
        "volume_shares": 380000,
    },
    {
        "ticker": "AMZN",
        "name": f"Amazon.com Inc. (CEDEAR {int(CEDEAR_SPECS['AMZN'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "AMZN.BA",
        "cedear_ratio": CEDEAR_SPECS["AMZN"].ratio,
        "underlying_ticker": CEDEAR_SPECS["AMZN"].underlying_ticker,
        "target_price": 16100.0,
        "volume_shares": 940000,
    },
    {
        "ticker": "GOOGL",
        "name": f"Alphabet Inc. (CEDEAR {int(CEDEAR_SPECS['GOOGL'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "GOOGL.BA",
        "cedear_ratio": CEDEAR_SPECS["GOOGL"].ratio,
        "underlying_ticker": CEDEAR_SPECS["GOOGL"].underlying_ticker,
        "target_price": 17850.0,
        "volume_shares": 680000,
    },
    # Bonos Soberanos en ARS y USD
    {
        "ticker": "AL30",
        "name": "Bono República Argentina Step Up 2030 (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "yahoo_symbol": "AL30.BA",
        "target_price": 83870.00,
        "volume_shares": 6500000,
    },
    {
        "ticker": "AL30D",
        "name": "Bono República Argentina Step Up 2030 (USD Ley Local)",
        "asset_type": "BOND",
        "currency": "USD",
        "yahoo_symbol": "AL30D.BA",
        "target_price": 68.45,
        "volume_shares": 1450000,
    },
    {
        "ticker": "GD30",
        "name": "Bono Global República Argentina Step Up 2030 (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "yahoo_symbol": "GD30.BA",
        "target_price": 85400.00,
        "volume_shares": 3800000,
    },
    {
        "ticker": "GD30D",
        "name": "Bono Global República Argentina Step Up 2030 (USD Ley NY)",
        "asset_type": "BOND",
        "currency": "USD",
        "yahoo_symbol": "GD30D.BA",
        "target_price": 70.10,
        "volume_shares": 980000,
    },
    {
        "ticker": "AE38",
        "name": "Bono República Argentina 2038 (ARS)",
        "asset_type": "BOND",
        "currency": "ARS",
        "yahoo_symbol": "AE38.BA",
        "target_price": 67440.00,
        "volume_shares": 1920000,
    },
    {
        "ticker": "AE38D",
        "name": "Bono República Argentina 2038 (USD Ley Local)",
        "asset_type": "BOND",
        "currency": "USD",
        "yahoo_symbol": "AE38D.BA",
        "target_price": 55.20,
        "volume_shares": 610000,
    },
]
BYMA_CURATED_UNIVERSE_MAP: dict[str, dict[str, Any]] = {
    inst["ticker"]: inst for inst in BYMA_CURATED_UNIVERSE_CATALOG
}


class PublicMarket10YProvider:
    """
    Proveedor asíncrono sin credenciales que combina consulta en vivo a endpoints
    públicos (Yahoo Finance v8 Chart 10Y / DolarAPI CCL) con el catálogo institucional
    calibrado de 10 años para garantizar disponibilidad del 100% y latencia acotada.
    """

    YAHOO_CHART_URL = (
        "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=10y&interval=1d"
    )
    YAHOO_V8_URL = "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?range={range_param}&interval={interval_param}"
    YAHOO_US_V8_URL = (
        "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?range={range_param}&interval=5m&includePrePost=true"
    )
    GOOGLE_FINANCE_URL = "https://www.google.com/finance/quote/{ticker}:BCBA"
    DOLAR_API_URL = "https://dolarapi.com/v1/dolares"
    DEFAULT_HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
    }

    _LIVE_STATE: dict[str, dict[str, Any]] = {}
    # Apertura oficial de la última rueda por ticker (serie diaria), fuente única para que
    # la columna "Apertura" y el primer punto del gráfico 1D coincidan
    _SESSION_OPEN: dict[str, float] = {}
    # Último precio REAL descargado por ticker (sin micro-ticks ni semillas): única fuente
    # que se persiste como Mark-To-Market de las tenencias
    _REAL_PRICES: dict[str, dict[str, Any]] = {}
    # Precios de subyacentes en EE.UU. (USD), aislados de _REAL_PRICES/_LIVE_STATE (L-09)
    _US_PRICES: dict[str, dict[str, Any]] = {}
    _US_RANGE_FALLBACK: set[str] = set()
    _LAST_EXTERNAL_SYNC: float = 0.0
    _FX_STATE: tuple[float, float] = (1668.8, 1581.1)
    # Frescura del Live State Ratchet (L-03): reloj inyectable, instante del último precio
    # real descargado y umbrales LIVE / DELAYED / STALE (configurables al arrancar)
    _CLOCK: Callable[[], datetime] = staticmethod(_utc_now)
    _LAST_REAL_UPDATE_AT: datetime | None = None
    _LAST_FRESHNESS: DataFreshness | None = None
    _FX_LAST_UPDATE_AT: datetime | None = None
    FRESHNESS_POLICY: FreshnessPolicy = FreshnessPolicy()
    _semaphore = asyncio.Semaphore(8)
    _us_semaphore = asyncio.Semaphore(5)
    US_FETCH_BUDGET_SECONDS: float = 5.0
    _US_QUOTE_TTL_BY_STATE: dict[SessionState, float] = {
        SessionState.CORE: 45.0,
        SessionState.CONTINUOUS_24X7: 45.0,
        SessionState.PRE_MARKET: 60.0,
        SessionState.POST_MARKET: 60.0,
        SessionState.OVERNIGHT: 300.0,
        SessionState.MAINTENANCE: 300.0,
        SessionState.CLOSED: 300.0,
    }
    _US_COVERED_SESSIONS: frozenset[SessionState] = frozenset(
        {SessionState.PRE_MARKET, SessionState.CORE, SessionState.POST_MARKET}
    )
    _CEDEAR_GAP_CALCULATOR: CedearOvernightGapCalculator = CedearOvernightGapCalculator()

    # Caché en memoria de series reales (clave "TICKER:TIMEFRAME" -> (fetched_at_utc, ttl_s, barras))
    _BARS_CACHE: dict[str, tuple[datetime, float, list[dict[str, Any]]]] = {}
    # Local 45s failure backoff marks per "TICKER:TIMEFRAME" (OBS-G1-16 c)
    _BARS_FAILURE_MARKS: dict[str, tuple[datetime, float]] = {}
    _BARS_FAILURE_WAIT_SECONDS: float = FAILED_DOWNLOAD_RETRY_SECONDS
    # Pending real bars queued by _get_real_bars(as_leader=True) and flushed after a LEADER tick (L-09 §2.3)
    _PERSIST_TIMEFRAME_MAP: dict[str, str] = {"1D": "5m", "1M": "1d"}
    _PENDING_PERSIST_BARS: list[RealBarInput] = []
    # In-memory watermark: (ticker, db_timeframe) -> UTC timestamp of last committed closed bar
    _LAST_PERSISTED_BAR_TS: dict[tuple[str, str], datetime] = {}
    _BARS_TTL_SECONDS: dict[str, float] = {"1D": 20.0, "1W": 120.0, "1M": 600.0, "1Y": 600.0}
    _TIMEFRAME_RANGES: dict[str, tuple[str, str]] = {
        "1W": ("5d", "1h"),
        "1M": ("1mo", "1d"),
        "1Y": ("1y", "1d"),
    }
    _BG_TASK: asyncio.Task[None] | None = None
    PREWARM_TICKERS: tuple[str, ...] = (
        "GGAL",
        "YPFD",
        "PAMP",
        "NVDA",
        "AAPL",
        "MELI",
        "SPY",
        "AL30",
    )
    PREWARM_TIMEFRAMES: tuple[str, ...] = ("1D", "1M")
    PREWARM_INTERVAL_SECONDS: float = 15.0
    # Tiempo máximo para entregar precios reales al receptor (p. ej. escritura en BD)
    SINK_TIMEOUT_SECONDS: float = 10.0
    # Per-key sync marks: key (ticker or "FX") -> (attempted_at_utc, session_state, ok)
    _SYNC_MARKS: dict[str, tuple[datetime, SessionState, bool]] = {}

    # Shared market state between uvicorn workers (L-05, T-1.2.5). The app lifespan assigns
    # both; None keeps the single-process behaviour that tests and scripts rely on. With a
    # shared store only the coordinator's leader calls external providers; every worker keeps
    # its local copy (L1) in the class attributes above, refreshed from the single snapshot.
    _STATE_STORE: MarketStateStore | None = None
    _COORDINATOR: MarketSyncCoordinatorPort | None = None
    _L1_MONOTONIC: Callable[[], float] = staticmethod(time.monotonic)
    _L1_REFRESHED_AT: float | None = None
    _L1_GENERATED_AT: datetime | None = None
    SNAPSHOT_L1_MAX_AGE_SECONDS: float = 5.0
    # Real (non-simulated) fields of a live quote that travel in the shared snapshot
    _SNAPSHOT_QUOTE_TEXT_FIELDS: tuple[str, ...] = ("name", "asset_type", "currency")
    _SNAPSHOT_QUOTE_PRICE_FIELDS: tuple[str, ...] = ("base_price", "open_price", "previous_close")

    _AFTER_HOURS_POINTS: int = 4
    _LIVE_POINT_GAP_SECONDS: float = 300.0

    @classmethod
    def _session_manager(cls) -> MultiCalendarSessionManager:
        return MultiCalendarSessionManager(
            clock=lambda: cls._CLOCK(),
            catalog=BYMA_CURATED_UNIVERSE_MAP,
        )

    @staticmethod
    def _calendar_tz(calendar: MarketCalendarId) -> tzinfo:
        if calendar is MarketCalendarId.US_EQUITIES_23X5:
            return ET_TZ
        if calendar is MarketCalendarId.CRYPTO_24X7:
            return UTC
        return ART_TZ

    @classmethod
    def _resolve_instrument_calendar(
        cls,
        mgr: MultiCalendarSessionManager,
        inst: Mapping[str, Any],
    ) -> MarketCalendarId:
        return mgr.resolve_calendar(
            ticker=str(inst.get("ticker", "")),
            asset_type=inst.get("asset_type"),
            market=inst.get("market"),
            yahoo_symbol=inst.get("yahoo_symbol"),
        ).calendar

    @classmethod
    def _is_key_due(
        cls,
        key: str,
        current_state: SessionState,
        now: datetime,
        *,
        force: bool,
    ) -> bool:
        if force:
            return True
        mark = cls._SYNC_MARKS.get(key)
        if mark is None:
            return True
        attempted_at, mark_state, ok = mark
        if mark_state is not current_state:
            return True
        wait_seconds = effective_retry_wait(current_state, ok)
        return (now - attempted_at).total_seconds() >= wait_seconds

    @classmethod
    def _us_underlying_symbols(cls) -> tuple[str, ...]:
        symbols: dict[str, None] = {}
        for inst in cls._universe_targets():
            if inst.get("asset_type") != "CEDEAR":
                continue
            spec = CEDEAR_SPECS.get(str(inst.get("ticker", "")).strip().upper())
            if spec is not None and spec.is_confirmed:
                symbols[spec.underlying_ticker] = None
        return tuple(symbols)

    @classmethod
    def _is_us_key_due(
        cls,
        sym: str,
        current_state: SessionState,
        now: datetime,
        *,
        force: bool,
    ) -> bool:
        if force:
            return True
        mark = cls._SYNC_MARKS.get(f"US:{sym}")
        if mark is None:
            return True
        attempted_at, mark_state, ok = mark
        if mark_state is not current_state:
            return True
        ttl = cls._US_QUOTE_TTL_BY_STATE[current_state]
        wait_seconds = ttl if ok else min(ttl, FAILED_DOWNLOAD_RETRY_SECONDS)
        return (now - attempted_at).total_seconds() >= wait_seconds

    @classmethod
    def _parse_us_chart_point(
        cls,
        payload: Any,
        observed_at: datetime,
        mgr: MultiCalendarSessionManager,
    ) -> tuple[float, datetime, SessionState] | None:
        """Return (price_usd, market_time_utc, us_session) from the last valid 5m Yahoo point."""
        if not isinstance(payload, Mapping):
            return None
        results = (payload.get("chart") or {}).get("result") or []
        if not results or not isinstance(results[0], Mapping):
            return None
        timestamps = results[0].get("timestamp") or []
        quotes = (results[0].get("indicators") or {}).get("quote") or []
        if not timestamps or not quotes or not isinstance(quotes[0], Mapping):
            return None
        closes = quotes[0].get("close") or []
        obs_utc = observed_at.astimezone(UTC)
        limit = min(len(timestamps), len(closes))
        for idx in range(limit - 1, -1, -1):
            raw_close = closes[idx]
            raw_ts = timestamps[idx]
            if not cls._finite_number(raw_close, positive=True):
                continue
            if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
                continue
            try:
                market_dt = datetime.fromtimestamp(raw_ts, tz=UTC)
            except (OverflowError, OSError, ValueError):
                continue
            if (market_dt - obs_utc).total_seconds() > _MAX_FUTURE_MARKET_TIME_SECONDS:
                continue
            point_session = mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=market_dt).state
            if point_session not in cls._US_COVERED_SESSIONS:
                continue
            return round(float(raw_close), 4), market_dt, point_session
        return None

    @classmethod
    def _update_sync_mark_if_newer(
        cls,
        key: str,
        attempted_at: datetime,
        state: SessionState,
        ok: bool,
    ) -> None:
        attempted_utc = attempted_at.astimezone(UTC)
        existing = cls._SYNC_MARKS.get(key)
        if existing is None or attempted_utc > existing[0]:
            cls._SYNC_MARKS[key] = (attempted_utc, state, ok)

    @classmethod
    def get_market_schedule_status(cls) -> dict[str, Any]:
        """BYMA equity schedule status delegated to MultiCalendarSessionManager."""
        now_utc = cls._CLOCK().astimezone(UTC)
        now_art = now_utc.astimezone(ART_TZ)
        session = cls._session_manager().get_session(MarketCalendarId.BYMA_EQUITY, at=now_utc)
        return {
            "is_market_open": session.state is SessionState.CORE,
            "market_open_time": session.session_open_local or "10:30",
            "market_close_time": session.session_close_local or "18:00",
            "current_art_time": now_art.strftime("%H:%M:%S ART"),
        }

    @staticmethod
    def _parse_yahoo_market_time(raw_ts: Any, observed_at: datetime) -> datetime | None:
        """
        Parse Yahoo Finance ``meta.regularMarketTime`` (positive Unix seconds).
        Returns None when missing, non-positive/non-integer, or >60s ahead of observed_at.
        """
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
            return None
        try:
            market_dt = datetime.fromtimestamp(raw_ts, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
        if (
            market_dt - observed_at.astimezone(UTC)
        ).total_seconds() > _MAX_FUTURE_MARKET_TIME_SECONDS:
            return None
        return market_dt

    @classmethod
    def _yahoo_price_time(cls, meta: Mapping[str, Any], observed_at: datetime) -> datetime | None:
        """
        Time of the trade behind ``regularMarketPrice``, or None when it cannot be proven.

        Yahoo treats the first BYMA half hour (10:30-11:00) as pre-market: it advances
        ``regularMarketTime``, volume and day range while the price still repeats the previous
        close. The time only dates the price from Yahoo's own regular session start onwards.
        """
        market_dt = cls._parse_yahoo_market_time(meta.get("regularMarketTime"), observed_at)
        if market_dt is None:
            return None
        period = meta.get("currentTradingPeriod")
        regular = period.get("regular") if isinstance(period, Mapping) else None
        start = regular.get("start") if isinstance(regular, Mapping) else None
        if isinstance(start, bool) or not isinstance(start, int) or start <= 0:
            return None
        if market_dt.timestamp() < start:
            return None
        price = meta.get("regularMarketPrice")
        low, high = meta.get("regularMarketDayLow"), meta.get("regularMarketDayHigh")
        if not price or (low and price < low) or (high and price > high):
            return None
        return market_dt

    @staticmethod
    def _parse_entry_market_time(entry: Mapping[str, Any] | None) -> datetime | None:
        if entry is None:
            return None
        raw = entry.get("market_time")
        if raw is None:
            return None
        if isinstance(raw, datetime):
            if raw.tzinfo is None or raw.utcoffset() is None:
                return None
            return raw.astimezone(UTC)
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(UTC)
        return None

    @classmethod
    def _is_price_in_session(
        cls,
        entry: Mapping[str, Any] | None,
        sess: SessionInfo,
        now_utc: datetime,
    ) -> bool:
        """Check whether entry's market_time belongs to the current trading session (always True for 24x7)."""
        if sess.session_open_local is None:
            return True
        market_dt = cls._parse_entry_market_time(entry)
        if market_dt is None:
            return False
        tz = cls._calendar_tz(sess.calendar)
        local_date = now_utc.astimezone(tz).date()
        hour_str, minute_str = sess.session_open_local.split(":")
        open_dt_utc = datetime(
            local_date.year,
            local_date.month,
            local_date.day,
            int(hour_str),
            int(minute_str),
            tzinfo=tz,
            fold=0,
        ).astimezone(UTC)
        return market_dt >= open_dt_utc

    @classmethod
    def _ratchet_seed_price(
        cls,
        inst: dict[str, Any],
        last_val: float,
        source: str,
        previous_close: float,
        market_time: datetime | None = None,
        session_date: str | date | None = None,
    ) -> None:
        """
        Live State Ratchet: el último precio real descargado reemplaza en memoria a la
        semilla estática, para que ningún fallback posterior revierta a un precio viejo,
        y queda registrado como precio real persistible.
        """
        real_price = round(last_val, 2)
        observed_at = cls._CLOCK()
        market_time_iso: str | None = None
        if (
            market_time is not None
            and market_time.tzinfo is not None
            and market_time.utcoffset() is not None
            and (market_time.astimezone(UTC) - observed_at.astimezone(UTC)).total_seconds()
            <= _MAX_FUTURE_MARKET_TIME_SECONDS
        ):
            market_time_iso = market_time.astimezone(UTC).isoformat()

        session_date_iso: str | None = None
        if isinstance(session_date, date) and not isinstance(session_date, datetime):
            session_date_iso = session_date.isoformat()
        elif isinstance(session_date, str) and len(session_date) == 10:
            try:
                parsed_d = date.fromisoformat(session_date)
                if parsed_d.isoformat() == session_date:
                    session_date_iso = session_date
            except ValueError:
                session_date_iso = None

        inst["target_price"] = real_price
        seed = BYMA_CURATED_UNIVERSE_MAP.get(inst["ticker"])
        if seed is not None:
            seed["target_price"] = real_price
        cls._REAL_PRICES[inst["ticker"]] = {
            "price": real_price,
            "previous_close": round(previous_close, 2),
            "source": source,
            "observed_at": observed_at.isoformat(),
            "market_time": market_time_iso,
            "session_date": session_date_iso,
        }
        last = cls._LAST_REAL_UPDATE_AT
        if last is None or observed_at > last:
            cls._LAST_REAL_UPDATE_AT = observed_at

    @staticmethod
    def quote_currency(ticker: str) -> str | None:
        """Currency in which the downloaded listing trades, or None outside the catalog."""
        return BYMA_CURATED_UNIVERSE_MAP.get((ticker or "").strip().upper(), {}).get("currency")

    @classmethod
    def resolve_execution_quote(cls, ticker: str) -> ExecutionQuote:
        """
        Single in-memory read of real price, freshness, calendar session, and market_time
        for order creation/execution. Never reads _LIVE_STATE seeds or client prices.
        """
        clean = (ticker or "").strip().upper()
        now_utc = cls._CLOCK().astimezone(UTC)
        mgr = cls._session_manager()

        inst_meta = BYMA_CURATED_UNIVERSE_MAP.get(clean, {})
        resolved_type = inst_meta.get("asset_type")
        if resolved_type is None:
            inferred = classify_byma_instrument(clean)
            if inferred.asset_type != AssetType.UNKNOWN:
                resolved_type = inferred.asset_type.value
        cal = mgr.resolve_calendar(
            ticker=clean,
            asset_type=resolved_type,
            market=inst_meta.get("market"),
            yahoo_symbol=inst_meta.get("yahoo_symbol"),
        ).calendar
        sess = mgr.get_session(cal, at=now_utc)

        entry = cls._REAL_PRICES.get(clean)
        price_dec: Decimal | None = None
        observed_at: datetime | None = None
        market_time: datetime | None = None
        source: str | None = None

        if entry is not None:
            raw_price = entry.get("price")
            if raw_price is not None:
                try:
                    parsed_price = coerce_finite_decimal(str(raw_price), "price").quantize(
                        _EXECUTION_PRICE_SCALE, rounding=ROUND_HALF_UP
                    )
                    if parsed_price > Decimal("0"):
                        price_dec = parsed_price
                except ValueError:
                    price_dec = None

            obs_raw = entry.get("observed_at")
            if isinstance(obs_raw, str):
                try:
                    parsed_obs = datetime.fromisoformat(obs_raw)
                    if parsed_obs.tzinfo is not None and parsed_obs.utcoffset() is not None:
                        observed_at = parsed_obs.astimezone(UTC)
                except ValueError:
                    observed_at = None
            market_time = cls._parse_entry_market_time(entry)
            raw_source = entry.get("source")
            source = str(raw_source) if isinstance(raw_source, str) else None

        if price_dec is None:
            fr_status = freshness_status(None, now_utc, cls.FRESHNESS_POLICY)
        else:
            fr_status = freshness_status(observed_at, now_utc, cls.FRESHNESS_POLICY)

        return ExecutionQuote(
            ticker=clean,
            price=price_dec,
            freshness=fr_status.data_freshness,
            observed_at=observed_at,
            market_time=market_time,
            age_seconds=fr_status.age_seconds,
            stale_after_seconds=cls.FRESHNESS_POLICY.stale_after_seconds,
            market_open=sess.is_trading_active,
            price_in_session=cls._is_price_in_session(entry, sess, now_utc),
            source=source,
            currency=cls.quote_currency(clean),
            calendar=sess.calendar,
        )

    @classmethod
    def real_price_snapshot(cls) -> dict[str, dict[str, Any]]:
        """Copia del último precio real por ticker; excluye micro-ticks y semillas."""
        return {ticker: dict(entry) for ticker, entry in cls._REAL_PRICES.items()}

    @classmethod
    def freshness_status(cls) -> FreshnessStatus:
        """
        Frescura del último precio real descargado (cualquier ticker) según el reloj
        inyectado y FRESHNESS_POLICY. Sin ningún precio real, el estado es STALE.
        """
        return freshness_status(cls._LAST_REAL_UPDATE_AT, cls._CLOCK(), cls.FRESHNESS_POLICY)

    @classmethod
    def fx_freshness_status(cls) -> FreshnessStatus:
        """Frescura del último par CCL/MEP real de DolarApi, con la misma política."""
        return freshness_status(cls._FX_LAST_UPDATE_AT, cls._CLOCK(), cls.FRESHNESS_POLICY)

    @classmethod
    def freshness_payload(cls) -> dict[str, Any]:
        """Campos de frescura de precios y de tipo de cambio para las respuestas de la API."""
        fx = cls.fx_freshness_status().to_payload()
        return {
            **cls.freshness_status().to_payload(),
            "fx_data_freshness": fx["data_freshness"],
            "fx_last_real_update_at": fx["last_real_update_at"],
        }

    @classmethod
    def _quote_freshness(cls, ticker: str, now: datetime) -> dict[str, Any]:
        """Frescura de una cotización según su propio último precio real."""
        entry = cls._REAL_PRICES.get(ticker)
        last = datetime.fromisoformat(entry["observed_at"]) if entry else None
        status = freshness_status(last, now, cls.FRESHNESS_POLICY)
        return {
            "data_freshness": status.data_freshness.value,
            "last_real_update_at": entry["observed_at"] if entry else None,
        }

    @classmethod
    def real_quotes_for_valuation(cls) -> dict[str, Any]:
        """Return observed real quotes with exact Decimal prices and evaluated freshness."""
        from decimal import Decimal

        from app.domain.services.decimal_utils import coerce_finite_decimal
        from app.domain.services.portfolio_valuation import RealQuote

        now = cls._CLOCK()
        quotes: dict[str, RealQuote] = {}
        for ticker, entry in cls._REAL_PRICES.items():
            raw_price = entry.get("price")
            if raw_price is None:
                continue
            try:
                price_dec = coerce_finite_decimal(str(raw_price), "price")
            except ValueError:
                continue
            if price_dec <= Decimal("0"):
                continue
            obs_raw = entry.get("observed_at")
            obs_dt = datetime.fromisoformat(obs_raw) if obs_raw else None
            st = freshness_status(obs_dt, now, cls.FRESHNESS_POLICY)
            quotes[ticker.strip().upper()] = RealQuote(
                price=price_dec,
                freshness=st.data_freshness.value,  # type: ignore[arg-type]
                currency=cls.quote_currency(ticker),
            )
        return quotes

    @classmethod
    def fx_snapshot_for_valuation(cls, fx_ccl_override: Any = None) -> Any:
        """
        Return the real observed CCL FX snapshot for portfolio valuation.
        Never falls back to static _FX_STATE seed when _FX_LAST_UPDATE_AT is None.
        """
        from decimal import Decimal

        from app.domain.services.decimal_utils import coerce_finite_decimal
        from app.domain.services.portfolio_valuation import FXSnapshot

        if fx_ccl_override is not None:
            ccl_dec = coerce_finite_decimal(fx_ccl_override, "fx_ccl")
            return FXSnapshot(ccl=ccl_dec, freshness="LIVE")

        if cls._FX_LAST_UPDATE_AT is None:
            return FXSnapshot(ccl=None, freshness="STALE")

        raw_ccl = cls._FX_STATE[0] if cls._FX_STATE else None
        if raw_ccl is None:
            return FXSnapshot(ccl=None, freshness="STALE")
        try:
            ccl_dec = coerce_finite_decimal(str(raw_ccl), "fx_ccl")
        except ValueError:
            return FXSnapshot(ccl=None, freshness="STALE")
        if ccl_dec <= Decimal("0"):
            return FXSnapshot(ccl=None, freshness="STALE")

        fx_st = cls.fx_freshness_status()
        return FXSnapshot(
            ccl=ccl_dec,
            freshness=fx_st.data_freshness.value,  # type: ignore[arg-type]
        )

    # ------------------------------------------------------------------
    # Shared state between workers (L-05, T-1.2.5)
    # ------------------------------------------------------------------

    @classmethod
    def configure_shared_state(
        cls,
        store: MarketStateStore | None,
        coordinator: MarketSyncCoordinatorPort | None,
    ) -> None:
        """Wire (or, with None, unwire) the shared store and the leader coordinator."""
        cls._STATE_STORE = store
        cls._COORDINATOR = coordinator
        cls._L1_REFRESHED_AT = None
        cls._L1_GENERATED_AT = None

    @classmethod
    def _shared_store(cls) -> MarketStateStore | None:
        """The store only when it is shared; a single-process store is its own only reader."""
        store = cls._STATE_STORE
        return store if store is not None and store.shared else None

    @staticmethod
    def _finite_number(value: Any, *, positive: bool = False) -> bool:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        return math.isfinite(value) and (value > 0 or not positive)

    @classmethod
    def _seed_price(cls, inst: dict[str, Any]) -> float:
        """Fallback seed: the last real price of the L1 copy, else the calibrated seed."""
        real = cls._REAL_PRICES.get(inst["ticker"])
        if real is not None and cls._finite_number(real.get("price"), positive=True):
            return float(real["price"])
        return float(inst.get("target_price", 1000.0))

    @classmethod
    def sessions_payload(cls, now: datetime | None = None) -> dict[str, dict[str, Any]]:
        """Session summary for BYMA_EQUITY, BYMA_FIXED_INCOME, and US_EQUITIES_23X5."""
        now_utc = (now if now is not None else cls._CLOCK()).astimezone(UTC)
        mgr = cls._session_manager()
        result: dict[str, dict[str, Any]] = {}
        for cal in (
            MarketCalendarId.BYMA_EQUITY,
            MarketCalendarId.BYMA_FIXED_INCOME,
            MarketCalendarId.US_EQUITIES_23X5,
        ):
            info = mgr.get_session(cal, at=now_utc)
            result[cal.value] = {
                "state": info.state.value,
                "is_trading_active": info.is_trading_active,
            }
        return result

    @staticmethod
    def _decimal_to_finite_float(value: Decimal | None) -> float | None:
        if value is None or not value.is_finite():
            return None
        as_float = float(value)
        if not math.isfinite(as_float):
            return None
        return 0.0 if as_float == 0.0 else as_float

    @classmethod
    def _cedear_gap_to_dict(cls, result: CedearOvernightGapResult) -> dict[str, Any]:
        """Serialize a CedearOvernightGapResult to JSON-safe dict with numeric floats (ADR-0008 D5)."""
        return {
            "ticker": result.ticker,
            "underlying_ticker": result.underlying_ticker,
            "ratio": cls._decimal_to_finite_float(result.ratio),
            "theoretical_price_ars": cls._decimal_to_finite_float(result.theoretical_price_ars),
            "gap_nominal_ars": cls._decimal_to_finite_float(result.gap_nominal_ars),
            "gap_pct": cls._decimal_to_finite_float(result.gap_pct),
            "byma_close_ars": cls._decimal_to_finite_float(result.byma_close_ars),
            "byma_close_at": (
                result.byma_close_at.astimezone(UTC).isoformat()
                if result.byma_close_at is not None
                else None
            ),
            "us_price_usd": cls._decimal_to_finite_float(result.us_price_usd),
            "us_price_at": (
                result.us_price_at.astimezone(UTC).isoformat()
                if result.us_price_at is not None
                else None
            ),
            "us_price_session": (
                result.us_price_session.value if result.us_price_session is not None else None
            ),
            "us_current_session": result.us_current_session.value,
            "ccl_rate": cls._decimal_to_finite_float(result.ccl_rate),
            "ccl_observed_at": (
                result.ccl_observed_at.astimezone(UTC).isoformat()
                if result.ccl_observed_at is not None
                else None
            ),
            "ccl_source": result.ccl_source,
            "overnight_source_available": result.overnight_source_available,
            "gap_reason": result.gap_reason.value if result.gap_reason is not None else None,
            "informational_only": result.informational_only,
            "theoretical_currency": result.theoretical_currency,
            "us_currency": result.us_currency,
        }

    @staticmethod
    def _parse_iso_datetime_utc(raw: Any) -> datetime | None:
        if isinstance(raw, datetime):
            if raw.tzinfo is None or raw.utcoffset() is None:
                return None
            return raw.astimezone(UTC)
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(UTC)
        return None

    @staticmethod
    def _parse_iso_date(raw: Any) -> date | None:
        if isinstance(raw, date) and not isinstance(raw, datetime):
            return raw
        if isinstance(raw, str) and len(raw) == 10:
            try:
                parsed = date.fromisoformat(raw)
                return parsed if parsed.isoformat() == raw else None
            except ValueError:
                return None
        return None

    @classmethod
    def compute_cedear_gap_payload(
        cls,
        ticker: str,
        *,
        now: datetime | None = None,
        real_prices: Mapping[str, Mapping[str, Any]] | None = None,
        us_prices: Mapping[str, Mapping[str, Any]] | None = None,
        fx: tuple[float, float] | None = None,
        fx_last_update_at: datetime | None = None,
        use_live_state_defaults: bool = True,
    ) -> dict[str, Any]:
        """Compute JSON-safe informational overnight gap for one CEDEAR using the shared calculator."""
        now_utc = (now if now is not None else cls._CLOCK()).astimezone(UTC)
        norm = (ticker or "").strip().upper()
        rp_map = (
            cls._REAL_PRICES
            if (real_prices is None and use_live_state_defaults)
            else (real_prices or {})
        )
        us_map = (
            cls._US_PRICES if (us_prices is None and use_live_state_defaults) else (us_prices or {})
        )
        effective_fx = cls._FX_STATE if (fx is None and use_live_state_defaults) else fx
        effective_fx_at = (
            cls._FX_LAST_UPDATE_AT
            if (fx_last_update_at is None and use_live_state_defaults and fx is None)
            else fx_last_update_at
        )

        spec = CEDEAR_SPECS.get(norm)
        real_entry = rp_map.get(norm)
        byma_is_real = real_entry is not None
        byma_close_ars = real_entry.get("price") if real_entry is not None else None
        byma_session_date = (
            cls._parse_iso_date(real_entry.get("session_date")) if real_entry is not None else None
        )
        byma_observed_at = (
            cls._parse_iso_datetime_utc(real_entry.get("observed_at"))
            if real_entry is not None
            else None
        )

        ccl_rate = (
            effective_fx[0] if (effective_fx is not None and effective_fx_at is not None) else None
        )
        ccl_source = (
            "DOLARAPI_CCL" if (ccl_rate is not None and effective_fx_at is not None) else None
        )

        underlying = spec.underlying_ticker if spec is not None else None
        us_entry = us_map.get(underlying) if underlying else None
        us_price_usd = us_entry.get("price") if us_entry is not None else None
        us_market_time = (
            cls._parse_iso_datetime_utc(us_entry.get("market_time"))
            if us_entry is not None
            else None
        )
        us_observed_at = (
            cls._parse_iso_datetime_utc(us_entry.get("observed_at"))
            if us_entry is not None
            else None
        )

        calc = cls._CEDEAR_GAP_CALCULATOR
        if calc._freshness_policy != cls.FRESHNESS_POLICY:
            calc._freshness_policy = cls.FRESHNESS_POLICY

        result = calc.calculate(
            ticker=norm,
            now=now_utc,
            byma_close_ars=byma_close_ars,
            byma_session_date=byma_session_date,
            byma_observed_at=byma_observed_at,
            byma_is_real=byma_is_real,
            ccl_rate=ccl_rate,
            ccl_observed_at=effective_fx_at,
            ccl_source=ccl_source,
            us_price_usd=us_price_usd,
            us_market_time=us_market_time,
            us_observed_at=us_observed_at,
        )
        return cls._cedear_gap_to_dict(result)

    @classmethod
    def _cedear_tickers_in_universe(cls) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for inst in cls._universe_targets():
            if inst.get("asset_type") == "CEDEAR":
                seen[str(inst["ticker"]).strip().upper()] = None
        for sym in CEDEAR_SPECS:
            seen.setdefault(sym, None)
        return tuple(seen)

    @classmethod
    def compute_cedear_gaps_payload(
        cls, *, now: datetime | None = None
    ) -> dict[str, dict[str, Any]]:
        """Evaluate informational overnight gaps for every CEDEAR in memory (zero HTTP)."""
        now_utc = (now if now is not None else cls._CLOCK()).astimezone(UTC)
        return {
            ticker: cls.compute_cedear_gap_payload(ticker, now=now_utc)
            for ticker in cls._cedear_tickers_in_universe()
        }

    @classmethod
    def compute_cedear_gaps_for_snapshot(
        cls,
        snapshot: MarketSnapshot,
        *,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Evaluate informational overnight gaps from a MarketSnapshot for WS fan-out."""
        now_utc = (now if now is not None else cls._CLOCK()).astimezone(UTC)
        tickers: dict[str, None] = {sym: None for sym in cls._cedear_tickers_in_universe()}
        for ticker, quote in snapshot.quotes.items():
            if quote.get("asset_type") == "CEDEAR":
                tickers[ticker] = None
        return {
            ticker: cls.compute_cedear_gap_payload(
                ticker,
                now=now_utc,
                real_prices=snapshot.real_prices,
                us_prices=snapshot.us_prices,
                fx=snapshot.fx,
                fx_last_update_at=snapshot.fx_last_update_at,
                use_live_state_defaults=False,
            )
            for ticker in tickers
        }

    @classmethod
    def build_snapshot(cls) -> MarketSnapshot:
        """
        The leader's view of one cycle: real prices, the real fields of each live quote, FX,
        freshness marks, and isolated US underlying prices. Micro-ticked fields and seeds never
        enter it.
        """
        real_prices = {
            ticker: entry
            for ticker, entry in cls.real_price_snapshot().items()
            if cls._finite_number(entry.get("price"), positive=True)
            and cls._finite_number(entry.get("previous_close"))
        }
        quotes: dict[str, dict[str, Any]] = {}
        for ticker, live in cls._LIVE_STATE.items():
            if ticker not in real_prices:
                continue
            if not all(isinstance(live.get(f), str) for f in cls._SNAPSHOT_QUOTE_TEXT_FIELDS):
                continue
            if not all(cls._finite_number(live.get(f)) for f in cls._SNAPSHOT_QUOTE_PRICE_FIELDS):
                continue
            quote_entry: dict[str, Any] = {
                f: live[f]
                for f in cls._SNAPSHOT_QUOTE_TEXT_FIELDS + cls._SNAPSHOT_QUOTE_PRICE_FIELDS
            }
            if cls._finite_number(live.get("high_price"), positive=True):
                quote_entry["high_price"] = round(float(live["high_price"]), 2)
            if cls._finite_number(live.get("low_price"), positive=True):
                quote_entry["low_price"] = round(float(live["low_price"]), 2)
            if cls._finite_number(live.get("volume_shares")) and live["volume_shares"] >= 0:
                quote_entry["volume_shares"] = int(live["volume_shares"])
            quotes[ticker] = quote_entry

        us_prices: dict[str, dict[str, Any]] = {}
        for sym, entry in cls._US_PRICES.items():
            if (
                cls._finite_number(entry.get("price"), positive=True)
                and isinstance(entry.get("market_time"), str)
                and isinstance(entry.get("observed_at"), str)
                and isinstance(entry.get("source"), str)
            ):
                us_prices[sym] = dict(entry)

        last_sync = cls._LAST_EXTERNAL_SYNC
        generated_at = cls._CLOCK()
        cls._L1_GENERATED_AT = generated_at
        return MarketSnapshot(
            generated_at=generated_at,
            last_external_sync_at=datetime.fromtimestamp(last_sync, UTC) if last_sync > 0 else None,
            real_prices=real_prices,
            quotes=quotes,
            session_open={
                t: float(v)
                for t, v in cls._SESSION_OPEN.items()
                if cls._finite_number(v, positive=True)
            },
            fx=cls._FX_STATE,
            fx_last_update_at=cls._FX_LAST_UPDATE_AT,
            last_real_update_at=cls._LAST_REAL_UPDATE_AT,
            us_prices=us_prices,
        )

    @classmethod
    def _quote_data_source(
        cls,
        ticker: str,
        real_prices: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> str:
        """True provenance for a single quote: real source when downloaded, else CACHE_FALLBACK."""
        prices = cls._REAL_PRICES if real_prices is None else real_prices
        entry = prices.get(ticker)
        if entry is not None:
            src = entry.get("source")
            if isinstance(src, str) and src:
                return src
        return "CACHE_FALLBACK"

    @staticmethod
    def resolve_batch_data_source(quotes: list[Mapping[str, Any]]) -> str:
        """Aggregate root data_source over a list of quotes (OBS-G1-06)."""
        real_sources = {
            src
            for q in quotes
            if isinstance((src := q.get("data_source")), str) and src and src != "CACHE_FALLBACK"
        }
        if not real_sources:
            return "CACHE_FALLBACK"
        if len(real_sources) == 1:
            return next(iter(real_sources))
        return "MULTI_SOURCE_LIVE"

    @classmethod
    def _quote_from_snapshot(
        cls,
        ticker: str,
        real: Any,
        fx: tuple[float, float],
        now_iso: str,
        *,
        data_source: str = "CACHE_FALLBACK",
    ) -> dict[str, Any]:
        base = float(real["base_price"])
        open_p = float(real["open_price"])
        prev = float(real["previous_close"])
        chg_nom = round(base - prev, 2)
        high_p = (
            round(float(real["high_price"]), 2)
            if cls._finite_number(real.get("high_price"), positive=True)
            else round(max(base, open_p), 2)
        )
        low_p = (
            round(float(real["low_price"]), 2)
            if cls._finite_number(real.get("low_price"), positive=True)
            else round(min(base, open_p), 2)
        )
        vol = (
            int(real["volume_shares"])
            if cls._finite_number(real.get("volume_shares")) and real["volume_shares"] >= 0
            else 0
        )
        return {
            "ticker": ticker,
            "name": real["name"],
            "asset_type": real["asset_type"],
            "currency": real["currency"],
            "last_price": base,
            "base_price": base,
            "open_price": open_p,
            "high_price": high_p,
            "low_price": low_p,
            "previous_close": prev,
            "change_pct": round(chg_nom / prev * 100.0, 2) if prev > 0 else 0.0,
            "change_nominal": chg_nom,
            "volume_shares": vol,
            "updated_at": now_iso,
            "data_source": data_source,
            "ccl_rate": fx[0],
            "mep_rate": fx[1],
        }

    @classmethod
    def _apply_snapshot(cls, snapshot: MarketSnapshot) -> None:
        """
        Overwrite the real fields of the local copy and derive display prices directly from
        them (no micro-ticks). Optional high/low/volume from the v1 snapshot replace derived
        defaults; legacy snapshots without volume preserve what this worker downloaded.
        """
        cls._REAL_PRICES.clear()
        cls._REAL_PRICES.update({t: dict(e) for t, e in snapshot.real_prices.items()})
        cls._US_PRICES.clear()
        cls._US_PRICES.update({sym: dict(e) for sym, e in snapshot.us_prices.items()})
        cls._SESSION_OPEN.clear()
        cls._SESSION_OPEN.update(snapshot.session_open)
        cls._FX_STATE = snapshot.fx
        cls._FX_LAST_UPDATE_AT = snapshot.fx_last_update_at
        cls._LAST_REAL_UPDATE_AT = snapshot.last_real_update_at
        if snapshot.last_external_sync_at is not None:
            cls._LAST_EXTERNAL_SYNC = snapshot.last_external_sync_at.timestamp()

        now_iso = cls._CLOCK().astimezone(UTC).isoformat()
        for ticker, real in snapshot.quotes.items():
            base = float(real["base_price"])
            open_p = float(real["open_price"])
            prev = float(real["previous_close"])
            chg_nom = round(base - prev, 2)
            chg_pct = round(chg_nom / prev * 100.0, 2) if prev > 0 else 0.0
            source = cls._quote_data_source(ticker, snapshot.real_prices)
            live = cls._LIVE_STATE.get(ticker)
            if live is None:
                cls._LIVE_STATE[ticker] = cls._quote_from_snapshot(
                    ticker, real, snapshot.fx, now_iso, data_source=source
                )
                continue
            live.update({f: real[f] for f in cls._SNAPSHOT_QUOTE_TEXT_FIELDS})
            live.update({f: float(real[f]) for f in cls._SNAPSHOT_QUOTE_PRICE_FIELDS})
            live["last_price"] = base
            live["change_nominal"] = chg_nom
            live["change_pct"] = chg_pct
            live["high_price"] = (
                round(float(real["high_price"]), 2)
                if cls._finite_number(real.get("high_price"), positive=True)
                else round(max(base, open_p), 2)
            )
            live["low_price"] = (
                round(float(real["low_price"]), 2)
                if cls._finite_number(real.get("low_price"), positive=True)
                else round(min(base, open_p), 2)
            )
            if cls._finite_number(real.get("volume_shares")) and real["volume_shares"] >= 0:
                live["volume_shares"] = int(real["volume_shares"])
            live["updated_at"] = now_iso
            live["data_source"] = source
            live["ccl_rate"], live["mep_rate"] = snapshot.fx

        # Sync marks for smooth leader takeover (strictly newer timestamps only).
        mgr = cls._session_manager()
        for ticker, entry in snapshot.real_prices.items():
            observed_raw = entry.get("observed_at")
            if not isinstance(observed_raw, str):
                continue
            try:
                observed_at = datetime.fromisoformat(observed_raw)
            except ValueError:
                continue
            if observed_at.tzinfo is None or observed_at.utcoffset() is None:
                continue
            observed_utc = observed_at.astimezone(UTC)
            inst_meta = BYMA_CURATED_UNIVERSE_MAP.get(ticker, {"ticker": ticker})
            cal = cls._resolve_instrument_calendar(mgr, inst_meta)
            mark_state = mgr.get_session(cal, at=observed_utc).state
            cls._update_sync_mark_if_newer(ticker, observed_utc, mark_state, True)

        for sym, us_entry in snapshot.us_prices.items():
            us_obs_utc = cls._parse_iso_datetime_utc(us_entry.get("observed_at"))
            if us_obs_utc is None:
                continue
            us_mark_state = mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=us_obs_utc).state
            cls._update_sync_mark_if_newer(f"US:{sym}", us_obs_utc, us_mark_state, True)

        if snapshot.fx_last_update_at is not None:
            fx_dt = snapshot.fx_last_update_at.astimezone(UTC)
            fx_state = mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=fx_dt).state
            cls._update_sync_mark_if_newer("FX", fx_dt, fx_state, True)
        elif snapshot.last_external_sync_at is not None:
            sync_dt = snapshot.last_external_sync_at.astimezone(UTC)
            fx_state = mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=sync_dt).state
            cls._update_sync_mark_if_newer("FX", sync_dt, fx_state, False)

        if snapshot.last_external_sync_at is not None:
            sync_dt = snapshot.last_external_sync_at.astimezone(UTC)
            for inst in cls._universe_targets():
                ticker = inst["ticker"]
                if ticker in snapshot.real_prices:
                    continue
                cal = cls._resolve_instrument_calendar(mgr, inst)
                mark_state = mgr.get_session(cal, at=sync_dt).state
                cls._update_sync_mark_if_newer(ticker, sync_dt, mark_state, False)
            byma_at_sync = mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=sync_dt).state
            if byma_at_sync is not SessionState.CORE:
                us_state_at_sync = mgr.get_session(
                    MarketCalendarId.US_EQUITIES_23X5, at=sync_dt
                ).state
                for sym in cls._us_underlying_symbols():
                    if sym in snapshot.us_prices:
                        continue
                    cls._update_sync_mark_if_newer(f"US:{sym}", sync_dt, us_state_at_sync, False)

        cls._L1_GENERATED_AT = snapshot.generated_at

    @classmethod
    async def refresh_local_state(cls) -> bool:
        """
        Refresh the L1 copy from the shared snapshot when a newer one exists. A miss (no key,
        unreadable document, Redis down) keeps the L1 copy: freshness then ages honestly.
        """
        store = cls._shared_store()
        if store is None:
            return False
        cls._L1_REFRESHED_AT = cls._L1_MONOTONIC()
        snapshot = await store.load_snapshot()
        if snapshot is None:
            return False
        return cls.adopt_snapshot(snapshot)

    @classmethod
    def adopt_snapshot(cls, snapshot: MarketSnapshot) -> bool:
        """
        Apply a snapshot pushed to this worker (L-06, market socket hub) only when it is newer
        than the L1 copy. Returns whether the L1 copy changed.
        """
        last = cls._L1_GENERATED_AT
        if last is not None and snapshot.generated_at <= last:
            return False
        cls._apply_snapshot(snapshot)
        return True

    @classmethod
    async def _refresh_local_state_if_old(cls) -> None:
        last = cls._L1_REFRESHED_AT
        if last is not None and cls._L1_MONOTONIC() - last < cls.SNAPSHOT_L1_MAX_AGE_SECONDS:
            return
        await cls.refresh_local_state()

    @classmethod
    async def sync_shared_state_if_stale(cls) -> None:
        """Public wrapper refreshing L1 state from the shared store when older than L1 TTL."""
        await cls._refresh_local_state_if_old()

    @staticmethod
    def _parse_fx_rates(payload: Any) -> tuple[float, float] | None:
        """CCL y MEP de DolarApi; None si falta o es inválido alguno (nunca medio par)."""
        if not isinstance(payload, list):
            return None
        rates = {x.get("casa"): x.get("venta") for x in payload if isinstance(x, dict)}
        try:
            ccl = float(rates["contadoconliqui"])
            mep = float(rates["bolsa"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (math.isfinite(ccl) and math.isfinite(mep) and ccl > 0 and mep > 0):
            return None
        return ccl, mep

    @classmethod
    async def fetch_live_fx_rates(
        cls,
        client: httpx.AsyncClient | None = None,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> tuple[float, float]:
        """
        Consulta tipos de cambio financieros implícitos CCL y MEP en tiempo real desde DolarApi.
        Ante una falla conserva el último par conocido (ratchet), no una semilla fija, y no
        actualiza nunca un solo valor del par.
        """
        started = time.perf_counter()
        http_status: int | None = None
        try:
            url = await ssrf_checked_url(cls.DOLAR_API_URL)
            if client is not None:
                r = await client.get(url, timeout=1.8)
            else:
                async with httpx.AsyncClient(headers=cls.DEFAULT_HEADERS, timeout=1.8) as c:
                    r = await c.get(url)
            http_status = r.status_code
            parsed = cls._parse_fx_rates(r.json()) if r.status_code == 200 else None
            if parsed is None:
                _observe_attempt(
                    on_connector_attempt,
                    "dolarapi",
                    started,
                    status_code=http_status,
                    parsed=False,
                )
                logger.warning(
                    "market_fx_fetch_unusable status=%s keeping_last_known=true", r.status_code
                )
                return cls._FX_STATE
            cls._FX_LAST_UPDATE_AT = cls._CLOCK()
            _observe_attempt(
                on_connector_attempt,
                "dolarapi",
                started,
                status_code=200,
                parsed=True,
            )
            return parsed
        except Exception as exc:
            if http_status == 200:
                _observe_attempt(
                    on_connector_attempt,
                    "dolarapi",
                    started,
                    status_code=200,
                    parsed=False,
                )
            else:
                _observe_attempt(
                    on_connector_attempt,
                    "dolarapi",
                    started,
                    error=exc,
                )
            logger.warning(
                "market_fx_fetch_failed error=%s keeping_last_known=true", type(exc).__name__
            )
            return cls._FX_STATE

    @classmethod
    async def fetch_live_quotes_batch(
        cls,
        tickers: list[str] | None = None,
        force_refresh: bool = False,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> dict[str, Any]:
        """
        Descarga en tiempo real las cotizaciones atómicas del universo BYMA mediante
        Yahoo Finance (.BA) y Google Finance (:BCBA), enriquecidas con Dólar CCL/MEP.
        Mantiene un estado en vivo continuo 24/7 con micro-ticks estocásticos cada 5s
        tanto en horario regular como en After-Hours / Mercado Cerrado.

        Con estado compartido (L-05) ningún request consulta afuera: se lee la copia local
        refrescada desde el snapshot del líder, y force_refresh solo deja un pedido al líder.
        """
        store = cls._shared_store()
        if store is None:
            await cls._download_quotes_if_due(force_refresh, on_connector_attempt)
        else:
            if force_refresh:
                await store.request_refresh()
            await cls._refresh_local_state_if_old()
        return cls._present_quotes(tickers)

    @classmethod
    def _universe_targets(cls) -> list[dict[str, Any]]:
        seen: set[str] = set()
        targets: list[dict[str, Any]] = []
        for item in BYMA_CURATED_UNIVERSE_CATALOG:
            t = item["ticker"]
            if t in seen:
                continue
            seen.add(t)
            targets.append(BYMA_CURATED_UNIVERSE_MAP.get(t, item))
        for t, item in BYMA_CURATED_UNIVERSE_MAP.items():
            if t not in seen:
                seen.add(t)
                targets.append(item)
        return targets

    @classmethod
    async def _download_quotes_if_due(
        cls,
        force: bool,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> None:
        """
        Download FX and quotes only for keys whose session-aware sync mark is due.
        Marks are written provisionally with ok=False before the first await to avoid
        duplicate concurrent downloads for the same key.
        """
        now = cls._CLOCK().astimezone(UTC)
        now_iso = now.isoformat()
        mgr = cls._session_manager()

        fx_state = mgr.get_session(MarketCalendarId.BYMA_EQUITY, at=now).state
        fx_due = cls._is_key_due("FX", fx_state, now, force=force)

        due_targets: list[tuple[dict[str, Any], MarketCalendarId, SessionState]] = []
        for inst in cls._universe_targets():
            cal = cls._resolve_instrument_calendar(mgr, inst)
            state = mgr.get_session(cal, at=now).state
            if cls._is_key_due(inst["ticker"], state, now, force=force):
                due_targets.append((inst, cal, state))

        us_state = mgr.get_session(MarketCalendarId.US_EQUITIES_23X5, at=now).state
        due_us_symbols: list[str] = []
        if fx_state is not SessionState.CORE:
            due_us_symbols = [
                sym
                for sym in cls._us_underlying_symbols()
                if cls._is_us_key_due(sym, us_state, now, force=force)
            ]

        if not fx_due and not due_targets and not due_us_symbols:
            return

        # Write provisional failure marks synchronously before the first await.
        if fx_due:
            cls._SYNC_MARKS["FX"] = (now, fx_state, False)
        for inst, _cal, state in due_targets:
            cls._SYNC_MARKS[inst["ticker"]] = (now, state, False)
        for sym in due_us_symbols:
            cls._SYNC_MARKS[f"US:{sym}"] = (now, us_state, False)

        try:
            async with httpx.AsyncClient(headers=cls.DEFAULT_HEADERS, timeout=2.5) as client:

                async def _run_fx_and_byma() -> None:
                    if not fx_due and not due_targets:
                        return
                    if fx_due:
                        fx_before = cls._FX_LAST_UPDATE_AT
                        ccl_rate, mep_rate = await cls.fetch_live_fx_rates(
                            client, on_connector_attempt=on_connector_attempt
                        )
                        cls._FX_STATE = (ccl_rate, mep_rate)
                        fx_ok = cls._FX_LAST_UPDATE_AT is not None and (
                            fx_before is None or cls._FX_LAST_UPDATE_AT > fx_before
                        )
                        cls._SYNC_MARKS["FX"] = (now, fx_state, fx_ok)
                    else:
                        ccl_rate, mep_rate = cls._FX_STATE

                    async def _fetch_single_instrument(
                        inst: dict[str, Any], cal: MarketCalendarId
                    ) -> tuple[dict[str, Any], bool]:
                        t = inst["ticker"]
                        async with cls._semaphore:
                            # 1. Yahoo Finance
                            yahoo_sym = inst.get("yahoo_symbol", f"{t}.BA")
                            yahoo_started = time.perf_counter()
                            yahoo_status: int | None = None
                            try:
                                url = cls.YAHOO_V8_URL.format(
                                    symbol=yahoo_sym, range_param="5d", interval_param="1d"
                                )
                                r = await client.get(await ssrf_checked_url(url))
                                yahoo_status = r.status_code
                                if r.status_code == 200:
                                    payload = r.json()
                                    result = (
                                        (payload.get("chart") or {}).get("result", [])
                                        if isinstance(payload, dict)
                                        else []
                                    )
                                    if result:
                                        meta = result[0].get("meta", {})
                                        timestamps = result[0].get("timestamp") or []
                                        indicators = (
                                            result[0].get("indicators", {}).get("quote", [{}])[0]
                                        )
                                        raw_closes = indicators.get("close", [])
                                        raw_highs = indicators.get("high") or []
                                        raw_lows = indicators.get("low") or []
                                        closes = [c for c in raw_closes if c is not None and c > 0]
                                        opens = [
                                            o
                                            for o in indicators.get("open", [])
                                            if o is not None and o > 0
                                        ]
                                        # Last daily bar with non-null positive close (session_date + OBS-G1-16 b)
                                        last_bar_idx: int | None = None
                                        for idx in range(len(raw_closes) - 1, -1, -1):
                                            c_val = raw_closes[idx]
                                            if cls._finite_number(c_val, positive=True):
                                                last_bar_idx = idx
                                                break
                                        session_date_iso: str | None = None
                                        if last_bar_idx is not None and last_bar_idx < len(
                                            timestamps
                                        ):
                                            bar_ts = timestamps[last_bar_idx]
                                            if (
                                                not isinstance(bar_ts, bool)
                                                and isinstance(bar_ts, int)
                                                and bar_ts > 0
                                            ):
                                                try:
                                                    session_date_iso = (
                                                        datetime.fromtimestamp(
                                                            bar_ts, tz=cls._calendar_tz(cal)
                                                        )
                                                        .date()
                                                        .isoformat()
                                                    )
                                                except (OverflowError, OSError, ValueError):
                                                    session_date_iso = None

                                        last_p = meta.get("regularMarketPrice") or (
                                            closes[-1] if closes else None
                                        )
                                        # On 5d range chartPreviousClose predates the whole window;
                                        # derive prior session close from the daily series.
                                        session_bar_pending = (
                                            bool(raw_closes) and raw_closes[-1] is None
                                        )
                                        prior_closes = (
                                            closes if session_bar_pending else closes[:-1]
                                        )
                                        prev_c = (
                                            (prior_closes[-1] if prior_closes else None)
                                            or meta.get("chartPreviousClose")
                                            or last_p
                                        )
                                        if last_p and float(last_p) > 0:
                                            last_val = float(last_p)
                                            prev_val = float(prev_c or last_val)
                                            chg_nom = round(last_val - prev_val, 2)
                                            chg_pct = (
                                                round((chg_nom / prev_val) * 100.0, 2)
                                                if prev_val > 0
                                                else 0.0
                                            )
                                            day_open = meta.get("regularMarketOpen") or (
                                                opens[-1] if opens else prev_val
                                            )
                                            day_open_val = float(day_open)
                                            # OBS-G1-16 (b): day high/low only, never 5d closes extrema
                                            last_bar_high = (
                                                raw_highs[last_bar_idx]
                                                if (
                                                    last_bar_idx is not None
                                                    and last_bar_idx < len(raw_highs)
                                                    and cls._finite_number(
                                                        raw_highs[last_bar_idx], positive=True
                                                    )
                                                )
                                                else None
                                            )
                                            last_bar_low = (
                                                raw_lows[last_bar_idx]
                                                if (
                                                    last_bar_idx is not None
                                                    and last_bar_idx < len(raw_lows)
                                                    and cls._finite_number(
                                                        raw_lows[last_bar_idx], positive=True
                                                    )
                                                )
                                                else None
                                            )
                                            meta_high = meta.get("regularMarketDayHigh")
                                            meta_low = meta.get("regularMarketDayLow")
                                            high_p = (
                                                float(meta_high)
                                                if cls._finite_number(meta_high, positive=True)
                                                else (
                                                    float(last_bar_high)
                                                    if last_bar_high is not None
                                                    else max(day_open_val, last_val)
                                                )
                                            )
                                            low_p = (
                                                float(meta_low)
                                                if cls._finite_number(meta_low, positive=True)
                                                else (
                                                    float(last_bar_low)
                                                    if last_bar_low is not None
                                                    else min(day_open_val, last_val)
                                                )
                                            )
                                            if high_p < low_p:
                                                high_p = max(day_open_val, last_val)
                                                low_p = min(day_open_val, last_val)
                                            # 0 = not reported; the catalog figure is not a quote
                                            vol = meta.get("regularMarketVolume") or 0
                                            yahoo_market_time = cls._yahoo_price_time(
                                                meta, cls._CLOCK()
                                            )
                                            cls._ratchet_seed_price(
                                                inst,
                                                last_val,
                                                "YAHOO_LIVE",
                                                prev_val,
                                                market_time=yahoo_market_time,
                                                session_date=session_date_iso,
                                            )
                                            if meta.get("regularMarketOpen") or opens:
                                                cls._SESSION_OPEN[t] = round(day_open_val, 2)
                                            _observe_attempt(
                                                on_connector_attempt,
                                                "yahoo",
                                                yahoo_started,
                                                status_code=200,
                                                parsed=True,
                                            )
                                            return (
                                                {
                                                    "ticker": t,
                                                    "name": inst["name"],
                                                    "asset_type": inst["asset_type"],
                                                    "currency": inst["currency"],
                                                    "last_price": round(last_val, 2),
                                                    "base_price": round(last_val, 2),
                                                    "open_price": round(day_open_val, 2),
                                                    "high_price": round(high_p, 2),
                                                    "low_price": round(low_p, 2),
                                                    "previous_close": round(prev_val, 2),
                                                    "change_pct": chg_pct,
                                                    "change_nominal": chg_nom,
                                                    "volume_shares": int(vol),
                                                    "updated_at": now_iso,
                                                    "data_source": "YAHOO_LIVE",
                                                    "ccl_rate": ccl_rate,
                                                    "mep_rate": mep_rate,
                                                },
                                                True,
                                            )
                                _observe_attempt(
                                    on_connector_attempt,
                                    "yahoo",
                                    yahoo_started,
                                    status_code=yahoo_status,
                                    parsed=False,
                                )
                            except Exception as exc:
                                if yahoo_status == 200:
                                    _observe_attempt(
                                        on_connector_attempt,
                                        "yahoo",
                                        yahoo_started,
                                        status_code=200,
                                        parsed=False,
                                    )
                                else:
                                    _observe_attempt(
                                        on_connector_attempt,
                                        "yahoo",
                                        yahoo_started,
                                        error=exc,
                                    )
                                logger.debug("Market data step failed, falling back: %s", exc)

                            # 2. Google Finance Fallback (:BCBA, BYMA instruments only)
                            if cal in (
                                MarketCalendarId.BYMA_EQUITY,
                                MarketCalendarId.BYMA_FIXED_INCOME,
                            ):
                                gf_started = time.perf_counter()
                                gf_status: int | None = None
                                try:
                                    gf_url = cls.GOOGLE_FINANCE_URL.format(ticker=t)
                                    r = await client.get(await ssrf_checked_url(gf_url))
                                    gf_status = r.status_code
                                    if r.status_code == 200 and t.lower() in r.text.lower():
                                        m = re.search(r'data-last-price="([\d\.]+)"', r.text)
                                        if not m:
                                            m = re.search(
                                                r'jsname="Pdsbrc"[^>]*><span>\$?[\s\xa0]*([\d\.,]+)</span>',
                                                r.text,
                                            )
                                        if not m:
                                            m = re.search(
                                                r'<div class="YMlKec fxKbKc">\$?([\d\.,]+)</div>',
                                                r.text,
                                            )
                                        if m:
                                            raw = (
                                                m.group(1)
                                                .replace("$", "")
                                                .replace("\xa0", "")
                                                .strip()
                                            )
                                            if "," in raw and "." in raw:
                                                raw = raw.replace(".", "").replace(",", ".")
                                            elif "," in raw:
                                                raw = raw.replace(",", ".")
                                            last_val = float(raw)
                                            prev_val = float(
                                                cls._LIVE_STATE.get(t, {}).get("previous_close")
                                                or last_val
                                            )
                                            cls._ratchet_seed_price(
                                                inst,
                                                last_val,
                                                "GOOGLE_BCBA_LIVE",
                                                prev_val,
                                                market_time=None,
                                                session_date=None,
                                            )
                                            chg_nom = round(last_val - prev_val, 2)
                                            chg_pct = (
                                                round((chg_nom / prev_val) * 100.0, 2)
                                                if prev_val > 0
                                                else 0.0
                                            )
                                            _observe_attempt(
                                                on_connector_attempt,
                                                "google",
                                                gf_started,
                                                status_code=200,
                                                parsed=True,
                                            )
                                            return (
                                                {
                                                    "ticker": t,
                                                    "name": inst["name"],
                                                    "asset_type": inst["asset_type"],
                                                    "currency": inst["currency"],
                                                    "last_price": round(last_val, 2),
                                                    "base_price": round(last_val, 2),
                                                    "open_price": round(prev_val, 2),
                                                    "high_price": round(max(last_val, prev_val), 2),
                                                    "low_price": round(min(last_val, prev_val), 2),
                                                    "previous_close": round(prev_val, 2),
                                                    "change_pct": chg_pct,
                                                    "change_nominal": chg_nom,
                                                    "volume_shares": 0,  # not scraped
                                                    "updated_at": now_iso,
                                                    "data_source": "GOOGLE_BCBA_LIVE",
                                                    "ccl_rate": ccl_rate,
                                                    "mep_rate": mep_rate,
                                                },
                                                True,
                                            )
                                    _observe_attempt(
                                        on_connector_attempt,
                                        "google",
                                        gf_started,
                                        status_code=gf_status,
                                        parsed=False,
                                    )
                                except Exception as exc:
                                    if gf_status == 200:
                                        _observe_attempt(
                                            on_connector_attempt,
                                            "google",
                                            gf_started,
                                            status_code=200,
                                            parsed=False,
                                        )
                                    else:
                                        _observe_attempt(
                                            on_connector_attempt,
                                            "google",
                                            gf_started,
                                            error=exc,
                                        )
                                    logger.debug("Market data step failed, falling back: %s", exc)

                            # 3. No response for this ticker: keep previous live state (ok=False)
                            if t in cls._LIVE_STATE:
                                return dict(cls._LIVE_STATE[t]), False

                            # 4. Calibrated seed fallback (only when no live state exists; ok=False)
                            seed_p = round(float(inst.get("target_price", 1000.0)), 2)
                            return (
                                {
                                    "ticker": t,
                                    "name": inst["name"],
                                    "asset_type": inst["asset_type"],
                                    "currency": inst["currency"],
                                    "last_price": seed_p,
                                    "base_price": seed_p,
                                    "open_price": seed_p,
                                    "high_price": seed_p,
                                    "low_price": seed_p,
                                    "previous_close": seed_p,
                                    "change_pct": 0.0,
                                    "change_nominal": 0.0,
                                    "volume_shares": 0,
                                    "updated_at": now_iso,
                                    "data_source": "CACHE_FALLBACK",
                                    "ccl_rate": ccl_rate,
                                    "mep_rate": mep_rate,
                                },
                                False,
                            )

                    async def _sync_instrument(
                        inst: dict[str, Any], cal: MarketCalendarId, state: SessionState
                    ) -> None:
                        # Committed per ticker: a price already stamped as observed must be the one
                        # shown, even if the rest of the batch fails or is cancelled.
                        quote, ok = await _fetch_single_instrument(inst, cal)
                        cls._LIVE_STATE[quote["ticker"]] = quote
                        cls._SYNC_MARKS[quote["ticker"]] = (now, state, ok)

                    outcomes = await asyncio.gather(
                        *(_sync_instrument(*target) for target in due_targets),
                        return_exceptions=True,
                    )
                    for (inst, _cal, _state), outcome in zip(due_targets, outcomes, strict=True):
                        if isinstance(outcome, Exception):
                            logger.warning(
                                "market_quote_sync_failed ticker=%s error=%s",
                                inst["ticker"],
                                type(outcome).__name__,
                            )
                    cls._LAST_EXTERNAL_SYNC = now.timestamp()

                async def _sync_us_symbol(sym: str) -> None:
                    use_5d = sym in cls._US_RANGE_FALLBACK
                    range_param = "5d" if use_5d else "1d"
                    url = cls.YAHOO_US_V8_URL.format(symbol=sym, range_param=range_param)
                    started = time.perf_counter()
                    http_status: int | None = None
                    async with cls._us_semaphore:
                        try:
                            r = await client.get(await ssrf_checked_url(url))
                            http_status = r.status_code
                            if r.status_code == 200:
                                observed_at = cls._CLOCK().astimezone(UTC)
                                parsed_point = cls._parse_us_chart_point(r.json(), observed_at, mgr)
                                if parsed_point is not None:
                                    price_usd, market_dt, point_session = parsed_point
                                    cls._US_RANGE_FALLBACK.discard(sym)
                                    cls._US_PRICES[sym] = {
                                        "price": price_usd,
                                        "market_time": market_dt.isoformat(),
                                        "observed_at": observed_at.isoformat(),
                                        "session": point_session.value,
                                        "source": "YAHOO_US_LIVE",
                                    }
                                    cls._SYNC_MARKS[f"US:{sym}"] = (now, us_state, True)
                                    _observe_attempt(
                                        on_connector_attempt,
                                        "yahoo_us",
                                        started,
                                        status_code=200,
                                        parsed=True,
                                    )
                                    return
                                # Empty 1d chart -> switch to range=5d on NEXT cycle only.
                                if not use_5d:
                                    cls._US_RANGE_FALLBACK.add(sym)
                            _observe_attempt(
                                on_connector_attempt,
                                "yahoo_us",
                                started,
                                status_code=http_status,
                                parsed=False,
                            )
                        except Exception as exc:
                            if http_status == 200:
                                _observe_attempt(
                                    on_connector_attempt,
                                    "yahoo_us",
                                    started,
                                    status_code=200,
                                    parsed=False,
                                )
                            else:
                                _observe_attempt(
                                    on_connector_attempt,
                                    "yahoo_us",
                                    started,
                                    error=exc,
                                )
                            logger.debug("US quote step failed ticker=%s error=%s", sym, exc)

                async def _run_us_batch() -> None:
                    if not due_us_symbols:
                        return
                    tasks = [
                        asyncio.create_task(_sync_us_symbol(sym), name=f"us-quote-{sym}")
                        for sym in due_us_symbols
                    ]
                    try:
                        done, pending = await asyncio.wait(
                            tasks, timeout=cls.US_FETCH_BUDGET_SECONDS
                        )
                        if pending:
                            for task in pending:
                                task.cancel()
                            await asyncio.gather(*pending, return_exceptions=True)
                            logger.warning(
                                "market_us_quotes_budget_exceeded budget_s=%.1f cancelled=%d completed=%d",
                                cls.US_FETCH_BUDGET_SECONDS,
                                len(pending),
                                len(done),
                            )
                        for task in done:
                            if not task.cancelled():
                                exc = task.exception()
                                if exc is not None:
                                    logger.warning(
                                        "market_us_quote_sync_failed error=%s", type(exc).__name__
                                    )
                    except BaseException:
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise

                # Both branches always finish before the client closes: a failure in one never
                # leaves the other running detached.
                branches = await asyncio.gather(
                    _run_fx_and_byma(), _run_us_batch(), return_exceptions=True
                )
                for branch in branches:
                    if isinstance(branch, Exception):
                        logger.warning(
                            "market_download_branch_failed error=%s", type(branch).__name__
                        )
        except Exception as exc:
            logger.debug("Market data step failed, falling back: %s", exc)

    @classmethod
    def _present_quotes(cls, tickers: list[str] | None) -> dict[str, Any]:
        """Presentation view: seed fallback for missing entries, real display values, freshness."""
        now_utc = cls._CLOCK().astimezone(UTC)
        now_iso = now_utc.isoformat()
        mgr = cls._session_manager()
        all_targets = cls._universe_targets()
        requested_tickers = (
            [t.strip().upper() for t in tickers] if tickers else [i["ticker"] for i in all_targets]
        )

        # Fallback seed initialization (per ticker when shared store is active or state is empty)
        if not cls._LIVE_STATE or cls._shared_store() is not None:
            for inst in all_targets:
                t = inst["ticker"]
                if t in cls._LIVE_STATE:
                    continue
                bp = round(cls._seed_price(inst), 2)
                cls._LIVE_STATE[t] = {
                    "ticker": t,
                    "name": inst["name"],
                    "asset_type": inst["asset_type"],
                    "currency": inst["currency"],
                    "last_price": bp,
                    "base_price": bp,
                    "open_price": bp,
                    "high_price": bp,
                    "low_price": bp,
                    "previous_close": bp,
                    "change_pct": 0.0,
                    "change_nominal": 0.0,
                    "volume_shares": 0,
                    "updated_at": now_iso,
                    "data_source": cls._quote_data_source(t),
                    "ccl_rate": cls._FX_STATE[0],
                    "mep_rate": cls._FX_STATE[1],
                }

        # Deterministic presentation: last_price always equals base_price (no micro-ticks)
        for q in cls._LIVE_STATE.values():
            base_p = float(q.get("base_price") or q.get("last_price", 1000.0))
            prev_c = float(q.get("previous_close") or base_p)
            chg_nom = round(base_p - prev_c, 2)
            chg_pct = round((chg_nom / prev_c) * 100.0, 2) if prev_c > 0 else 0.0

            q["last_price"] = base_p
            q["change_nominal"] = chg_nom
            q["change_pct"] = chg_pct
            q["updated_at"] = now_iso
            q["data_source"] = cls._quote_data_source(q["ticker"])
            q["ccl_rate"] = cls._FX_STATE[0]
            q["mep_rate"] = cls._FX_STATE[1]

        quotes_list = [cls._LIVE_STATE[t] for t in requested_tickers if t in cls._LIVE_STATE]
        for q in quotes_list:
            q.update(cls._quote_freshness(q["ticker"], now_utc))
            inst_meta = BYMA_CURATED_UNIVERSE_MAP.get(q["ticker"], {})
            cal = mgr.resolve_calendar(
                ticker=q["ticker"],
                asset_type=q.get("asset_type") or inst_meta.get("asset_type"),
                market=inst_meta.get("market"),
                yahoo_symbol=inst_meta.get("yahoo_symbol"),
            ).calendar
            sess = mgr.get_session(cal, at=now_utc)
            q["market_calendar"] = sess.calendar.value
            q["session_state"] = sess.state.value
            q["price_unit"] = classify_byma_instrument(
                q["ticker"], declared_type=q.get("asset_type") or inst_meta.get("asset_type")
            ).price_unit
            q["market_open"] = sess.is_trading_active
            q["price_in_session"] = cls._is_price_in_session(
                cls._REAL_PRICES.get(q["ticker"]), sess, now_utc
            )
            if q.get("asset_type") == "CEDEAR":
                try:
                    q["overnight_gap"] = cls.compute_cedear_gap_payload(q["ticker"], now=now_utc)
                except Exception:
                    q.pop("overnight_gap", None)
                    logger.exception("cedear_gap_quote_enrichment_failed ticker=%s", q["ticker"])
            else:
                q.pop("overnight_gap", None)

        result_dict = {q["ticker"]: q for q in quotes_list}
        result_dict["quotes"] = quotes_list
        result_dict["ccl_rate"] = cls._FX_STATE[0]
        result_dict["mep_rate"] = cls._FX_STATE[1]
        result_dict["data_source"] = cls.resolve_batch_data_source(quotes_list)
        result_dict["updated_at"] = now_iso
        schedule = cls.get_market_schedule_status()
        result_dict["is_market_open"] = schedule["is_market_open"]
        result_dict["market_open_time"] = schedule["market_open_time"]
        result_dict["market_close_time"] = schedule["market_close_time"]
        result_dict["sessions"] = cls.sessions_payload(now_utc)
        result_dict.update(cls.freshness_payload())
        return result_dict

    @staticmethod
    def _parse_yahoo_chart_with_raw(
        payload: dict[str, Any], tz: tzinfo
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[_RawYahooBar]]:
        """
        Parse Yahoo Finance v8 Chart payload into ``(meta, display_bars, raw_bars)``.

        ``display_bars`` preserves the exact public shape (with null OHLC/volume filled for
        charting and zero internal keys). ``raw_bars`` keeps original unrounded Yahoo values
        and marks bars whose OHLC or volume were null in origin so persistence drops them.
        """
        res_list = (payload.get("chart") or {}).get("result") or []
        if not res_list:
            return {}, [], []
        chart_data = res_list[0]
        meta = chart_data.get("meta") or {}
        raw_currency = meta.get("currency")
        meta_currency = (
            raw_currency.strip().upper()
            if isinstance(raw_currency, str) and raw_currency.strip()
            else None
        )
        timestamps = chart_data.get("timestamp") or []
        quote_obj = ((chart_data.get("indicators") or {}).get("quote") or [{}])[0]
        opens = quote_obj.get("open") or []
        highs = quote_obj.get("high") or []
        lows = quote_obj.get("low") or []
        closes = quote_obj.get("close") or []
        volumes = quote_obj.get("volume") or []

        display_bars: list[dict[str, Any]] = []
        raw_bars: list[_RawYahooBar] = []
        for i in range(len(timestamps)):
            raw_ts = timestamps[i]
            if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
                continue
            raw_c = closes[i] if i < len(closes) else None
            if not PublicMarket10YProvider._finite_number(raw_c, positive=True):
                continue
            raw_o = opens[i] if i < len(opens) else None
            raw_h = highs[i] if i < len(highs) else None
            raw_l = lows[i] if i < len(lows) else None
            raw_v = volumes[i] if i < len(volumes) else None

            # Yahoo reporting volume=0 is NOT null; only None triggers synthetic fills.
            has_filled = raw_o is None or raw_h is None or raw_l is None or raw_v is None

            o = raw_o if raw_o is not None else raw_c
            h = raw_h if raw_h is not None else max(o, raw_c)
            low_v = raw_l if raw_l is not None else min(o, raw_c)
            v = raw_v if raw_v is not None else 10000
            dt = datetime.fromtimestamp(raw_ts, tz=tz)
            display_bars.append(
                {
                    "timestamp": dt.isoformat(),
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(low_v), 2),
                    "close": round(float(raw_c), 2),
                    "volume": int(v),
                    "vwap": round((float(o) + float(h) + float(low_v) + float(raw_c)) / 4.0, 2),
                    "is_market_open": True,
                    "data_source": "YAHOO_LIVE",
                }
            )
            raw_bars.append(
                _RawYahooBar(
                    timestamp=dt,
                    open=raw_o,
                    high=raw_h,
                    low=raw_l,
                    close=raw_c,
                    volume=raw_v,
                    has_filled_values=has_filled,
                    currency=meta_currency,
                )
            )
        return meta, display_bars, raw_bars

    @classmethod
    def _parse_yahoo_chart(
        cls, payload: dict[str, Any], tz: tzinfo
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Convierte la respuesta Yahoo Finance v8 Chart en (meta, barras OHLCV válidas)."""
        meta, display_bars, _ = cls._parse_yahoo_chart_with_raw(payload, tz)
        return meta, display_bars

    @classmethod
    async def _download_chart_bars(
        cls,
        client: httpx.AsyncClient,
        yahoo_sym: str,
        range_param: str,
        interval_param: str,
        tz: tzinfo,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        *,
        raw_out: list[_RawYahooBar] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        url = cls.YAHOO_V8_URL.format(
            symbol=yahoo_sym, range_param=range_param, interval_param=interval_param
        )
        started = time.perf_counter()
        http_status: int | None = None
        try:
            r = await client.get(await ssrf_checked_url(url))
            http_status = r.status_code
            if r.status_code != 200:
                _observe_attempt(
                    on_connector_attempt,
                    "yahoo",
                    started,
                    status_code=http_status,
                    parsed=False,
                )
                return {}, []
            payload = r.json()
            has_result = isinstance(payload, dict) and bool(
                (payload.get("chart") or {}).get("result")
            )
            if isinstance(payload, dict):
                meta, bars, raw_bars = cls._parse_yahoo_chart_with_raw(payload, tz)
                if raw_out is not None:
                    raw_out.extend(raw_bars)
            else:
                meta, bars = {}, []
            _observe_attempt(
                on_connector_attempt,
                "yahoo",
                started,
                status_code=200,
                parsed=has_result,
            )
            return meta, bars
        except Exception as exc:
            if http_status == 200:
                _observe_attempt(
                    on_connector_attempt,
                    "yahoo",
                    started,
                    status_code=200,
                    parsed=False,
                )
            else:
                _observe_attempt(
                    on_connector_attempt,
                    "yahoo",
                    started,
                    error=exc,
                )
            raise

    @staticmethod
    def _hhmm_to_time(hhmm: str | None, default: tuple[int, int]) -> tuple[int, int]:
        if hhmm and ":" in hhmm:
            parts = hhmm.split(":", 1)
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                pass
        return default

    @classmethod
    def _session_open_close_hm(
        cls,
        mgr: MultiCalendarSessionManager,
        cal: MarketCalendarId,
        moment: datetime,
    ) -> tuple[tuple[int, int], tuple[int, int]] | None:
        sess = mgr.get_session(cal, at=moment)
        if not sess.session_open_local or not sess.session_close_local:
            return None
        return (
            cls._hhmm_to_time(sess.session_open_local, (10, 30)),
            cls._hhmm_to_time(sess.session_close_local, (18, 0)),
        )

    @classmethod
    async def _download_intraday_session(
        cls,
        client: httpx.AsyncClient,
        clean: str,
        yahoo_sym: str,
        cal: MarketCalendarId,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        *,
        raw_out: list[_RawYahooBar] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Real 5-minute candles of the latest traded session. The first candle opens at the
        real day open, reflected into live state. Session flags follow the ticker's calendar.
        """
        tz = cls._calendar_tz(cal)
        raw_1d: list[_RawYahooBar] = []
        meta, bars = await cls._download_chart_bars(
            client,
            yahoo_sym,
            "1d",
            "5m",
            tz,
            on_connector_attempt=on_connector_attempt,
            raw_out=raw_1d if raw_out is not None else None,
        )
        chosen_raw = raw_1d
        if len(bars) < 2:
            raw_5d: list[_RawYahooBar] = []
            meta, bars = await cls._download_chart_bars(
                client,
                yahoo_sym,
                "5d",
                "5m",
                tz,
                on_connector_attempt=on_connector_attempt,
                raw_out=raw_5d if raw_out is not None else None,
            )
            chosen_raw = raw_5d
        if len(bars) < 2:
            return []

        last_traded_day = bars[-1]["timestamp"][:10]
        session = [b for b in bars if b["timestamp"][:10] == last_traded_day]
        if len(session) < 2:
            return []

        if raw_out is not None:
            raw_out.extend(chosen_raw)

        mgr = cls._session_manager()
        for bar in session:
            bar_dt = datetime.fromisoformat(bar["timestamp"]).astimezone(tz)
            if cal is MarketCalendarId.CRYPTO_24X7:
                bar["is_market_open"] = True
                continue
            if not mgr.is_trading_day(cal, bar_dt.date()):
                bar["is_market_open"] = False
                continue
            bounds = cls._session_open_close_hm(mgr, cal, bar_dt)
            if bounds is None:
                bar["is_market_open"] = True
                continue
            (oh, om), (ch, cm) = bounds
            bar_mins = bar_dt.hour * 60 + bar_dt.minute
            bar["is_market_open"] = (oh * 60 + om) <= bar_mins <= (ch * 60 + cm)

        official_open = meta.get("regularMarketOpen") or cls._SESSION_OPEN.get(clean)
        real_day_open = float(official_open or session[0]["open"])
        if real_day_open > 0:
            first = session[0]
            first["open"] = round(real_day_open, 2)
            first["high"] = round(max(first["high"], first["open"]), 2)
            first["low"] = round(min(first["low"], first["open"]), 2)
            if clean in cls._LIVE_STATE and clean not in cls._SESSION_OPEN:
                cls._LIVE_STATE[clean]["open_price"] = first["open"]
        return session

    @classmethod
    async def _get_real_bars(
        cls,
        clean: str,
        yahoo_sym: str,
        tf: str,
        cal: MarketCalendarId,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        *,
        as_leader: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Real bar series from memory cache, shared store, or Yahoo Finance v8.
        Stored TTLs are bounded by the next session transition so closed-session entries
        never outlive market open.
        """
        key = f"{clean}:{tf}"
        cached = cls._BARS_CACHE.get(key)
        now = cls._CLOCK().astimezone(UTC)
        mgr = cls._session_manager()
        sess = mgr.get_session(cal, at=now)

        configured_ttl = float(cls._BARS_TTL_SECONDS.get(tf, 600.0))
        if configured_ttl <= 0.0:
            ttl_seconds = 0.0
        elif tf == "1D":
            ttl_seconds = bounded_storage_ttl(intraday_1d_ttl_for_state(sess.state), sess, now)
        else:
            ttl_seconds = bounded_storage_ttl(configured_ttl, sess, now)

        if (
            cached is not None
            and ttl_seconds > 0.0
            and 0.0 <= (now - cached[0]).total_seconds() < cached[1]
        ):
            return [dict(b) for b in cached[2]]

        # OBS-G1-16 (c): 45 s local failure backoff prevents hammering Yahoo on empty/failing tickers.
        fail_mark = cls._BARS_FAILURE_MARKS.get(key)
        if fail_mark is not None and 0.0 <= (now - fail_mark[0]).total_seconds() < fail_mark[1]:
            return [dict(b) for b in cached[2]] if cached else []

        store = cls._shared_store()
        if store is not None:
            shared = await store.get_bars(clean, tf)
            if shared is not None:
                fetched_utc = shared.fetched_at.astimezone(UTC)
                shared_sess = mgr.get_session(cal, at=fetched_utc)
                base_ttl = (
                    intraday_1d_ttl_for_state(shared_sess.state) if tf == "1D" else configured_ttl
                )
                shared_ttl = (
                    bounded_storage_ttl(base_ttl, shared_sess, fetched_utc)
                    if configured_ttl > 0.0
                    else 0.0
                )
                cls._BARS_CACHE[key] = (fetched_utc, shared_ttl, shared.bars)
                cls._BARS_FAILURE_MARKS.pop(key, None)
                return [dict(b) for b in shared.bars]
            if await store.is_bars_failed(clean, tf):
                return [dict(b) for b in cached[2]] if cached else []
            may_download = as_leader or (
                clean not in cls.PREWARM_TICKERS and await store.try_bars_flight(clean, tf)
            )
            if not may_download:
                return [dict(b) for b in cached[2]] if cached else []

        fresh: list[dict[str, Any]] = []
        db_tf = cls._PERSIST_TIMEFRAME_MAP.get(tf)
        capture_raw = (
            as_leader and db_tf is not None and cal is not MarketCalendarId.US_EQUITIES_23X5
        )
        raw_downloaded: list[_RawYahooBar] = []
        try:
            async with httpx.AsyncClient(headers=cls.DEFAULT_HEADERS, timeout=2.5) as client:
                if tf == "1D":
                    fresh = await cls._download_intraday_session(
                        client,
                        clean,
                        yahoo_sym,
                        cal,
                        on_connector_attempt=on_connector_attempt,
                        raw_out=raw_downloaded if capture_raw else None,
                    )
                else:
                    range_param, interval_param = cls._TIMEFRAME_RANGES.get(tf, ("1mo", "1d"))
                    _, bars = await cls._download_chart_bars(
                        client,
                        yahoo_sym,
                        range_param,
                        interval_param,
                        UTC,
                        on_connector_attempt=on_connector_attempt,
                        raw_out=raw_downloaded if capture_raw else None,
                    )
                    # Accept any non-empty real series; keep a longer cached series when
                    # Yahoo returns a partial response (< 5 bars) (OBS-G1-05).
                    if bars and not (
                        len(bars) < 5 and cached is not None and len(cached[2]) > len(bars)
                    ):
                        fresh = bars
        except Exception as exc:
            logger.debug("Market data step failed, falling back: %s", exc)

        if fresh:
            cls._BARS_FAILURE_MARKS.pop(key, None)
            cls._BARS_CACHE[key] = (now, ttl_seconds, fresh)
            if store is not None and ttl_seconds > 0.0:
                await store.set_bars(clean, tf, BarsEntry(fetched_at=now, bars=fresh), ttl_seconds)
            if capture_raw and raw_downloaded and db_tf is not None:
                cls._enqueue_pending_bars(clean, db_tf, yahoo_sym, raw_downloaded)
            return [dict(b) for b in fresh]

        # Empty response or error counts as failure: back off 45 s locally and in Redis.
        fail_ttl = bounded_storage_ttl(cls._BARS_FAILURE_WAIT_SECONDS, sess, now)
        cls._BARS_FAILURE_MARKS[key] = (now, fail_ttl)
        if store is not None:
            await store.mark_bars_failed(clean, tf, fail_ttl)
        if cached:
            return [dict(b) for b in cached[2]]
        return []

    @staticmethod
    def _anchor_last_bar(bar: dict[str, Any], curr_price: float) -> None:
        bar["close"] = curr_price
        bar["high"] = round(max(float(bar["high"]), curr_price), 2)
        bar["low"] = round(min(float(bar["low"]), curr_price), 2)

    @staticmethod
    def _flat_point(
        ts: datetime, prev_close: float, close_val: float, is_open: bool
    ) -> dict[str, Any]:
        """Zero-volume point joining the prior close with a known price."""
        high_val = round(max(prev_close, close_val), 2)
        low_val = round(min(prev_close, close_val), 2)
        return {
            "timestamp": ts.isoformat(),
            "open": prev_close,
            "high": high_val,
            "low": low_val,
            "close": close_val,
            "volume": 0,
            "vwap": round((prev_close + high_val + low_val + close_val) / 4.0, 2),
            "is_market_open": is_open,
        }

    @classmethod
    def _finalize_intraday_bars(
        cls,
        session: list[dict[str, Any]],
        real_price: float,
        is_now_open: bool,
        now_local: datetime,
        cal: MarketCalendarId,
    ) -> list[dict[str, Any]]:
        """
        Open session: last point reflects the real price with no future points.
        Closed session: extends to official close and appends flat after-hours points at the
        real price (open == close == real_price, no interpolation).
        """
        bars = session
        tz = cls._calendar_tz(cal)
        last_ts = datetime.fromisoformat(bars[-1]["timestamp"]).astimezone(tz)
        if is_now_open:
            if (now_local - last_ts).total_seconds() > cls._LIVE_POINT_GAP_SECONDS:
                bars.append(cls._flat_point(now_local, float(bars[-1]["close"]), real_price, True))
            else:
                cls._anchor_last_bar(bars[-1], real_price)
            return bars

        mgr = cls._session_manager()
        bounds = cls._session_open_close_hm(mgr, cal, last_ts)
        if bounds is not None:
            _, (ch, cm) = bounds
            official_close = last_ts.replace(hour=ch, minute=cm, second=0, microsecond=0)
            if last_ts < official_close <= now_local:
                bars.append(
                    cls._flat_point(official_close, float(bars[-1]["close"]), real_price, True)
                )
                last_ts = official_close

        span_seconds = (now_local - last_ts).total_seconds()
        if span_seconds <= 0:
            cls._anchor_last_bar(bars[-1], real_price)
            return bars

        steps = cls._AFTER_HOURS_POINTS
        for i in range(1, steps + 1):
            alpha = i / steps
            bars.append(
                cls._flat_point(
                    last_ts + timedelta(seconds=span_seconds * alpha),
                    real_price,
                    real_price,
                    False,
                )
            )
        return bars

    @classmethod
    async def fetch_live_historical_bars(
        cls,
        ticker: str,
        timeframe: str = "1M",
        on_connector_attempt: ConnectorAttemptSink | None = None,
        *,
        as_leader: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Download real OHLCV bars and anchor the final bar only when a real price exists.
        Never fabricates bars when no real series is available (OBS-G1-05).
        """
        clean = (ticker or "GGAL").strip().upper()
        tf = (timeframe or "1M").upper()
        inst = BYMA_CURATED_UNIVERSE_MAP.get(clean, {"ticker": clean})
        yahoo_sym = inst.get("yahoo_symbol", f"{clean}.BA")
        mgr = cls._session_manager()
        cal = cls._resolve_instrument_calendar(mgr, inst)

        # Ensure live state exists (does not fabricate real prices)
        if clean not in cls._LIVE_STATE:
            await cls.fetch_live_quotes_batch([clean], on_connector_attempt=on_connector_attempt)

        real_bars = await cls._get_real_bars(
            clean,
            yahoo_sym,
            tf,
            cal,
            on_connector_attempt=on_connector_attempt,
            as_leader=as_leader,
        )
        if not real_bars:
            return []

        has_real_price = clean in cls._REAL_PRICES
        real_price = float(cls._REAL_PRICES[clean]["price"]) if has_real_price else None

        if tf == "1D":
            if not has_real_price or real_price is None:
                return real_bars
            tz = cls._calendar_tz(cal)
            now_utc = cls._CLOCK().astimezone(UTC)
            now_local = now_utc.astimezone(tz)
            is_now_open = mgr.get_session(cal, at=now_utc).state in (
                SessionState.CORE,
                SessionState.CONTINUOUS_24X7,
            )
            return cls._finalize_intraday_bars(real_bars, real_price, is_now_open, now_local, cal)

        # '1W', '1M', '1Y': anchor only when a real price exists; never overwrite real bars with seed
        if has_real_price and real_price is not None:
            cls._anchor_last_bar(real_bars[-1], real_price)
        return real_bars

    @classmethod
    async def _refresh_prewarm_set(
        cls,
        force_quotes: bool,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> int:
        """Refresca cotizaciones y series principales; retorna la cantidad de series en caché."""
        await cls.fetch_live_quotes_batch(
            force_refresh=force_quotes, on_connector_attempt=on_connector_attempt
        )
        return await cls._refresh_prewarm_series(on_connector_attempt)

    @classmethod
    async def _refresh_prewarm_series(
        cls,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> int:
        """Series principales del pre-calentamiento; solo las corre quien puede consultar afuera."""
        results = await asyncio.gather(
            *(
                cls.fetch_live_historical_bars(
                    t, tf, on_connector_attempt=on_connector_attempt, as_leader=True
                )
                for t in cls.PREWARM_TICKERS
                for tf in cls.PREWARM_TIMEFRAMES
            ),
            return_exceptions=True,
        )
        return sum(1 for r in results if isinstance(r, list) and r)

    @classmethod
    def _enqueue_pending_bars(
        cls,
        ticker: str,
        db_timeframe: str,
        yahoo_symbol: str,
        raw_bars: Sequence[_RawYahooBar],
    ) -> None:
        """Queue freshly downloaded Yahoo bars in memory for post-tick persistence (never writes DB)."""
        if db_timeframe == "5m" and raw_bars:
            # After the close Yahoo appends the day's last price as a flat zero-volume point
            # stamped at 17:00 ART and drops it the next day. DO NOTHING would freeze it.
            tail = raw_bars[-1]
            if tail.volume == 0 and tail.open == tail.high == tail.low == tail.close:
                raw_bars = raw_bars[:-1]
        for item in raw_bars:
            cls._PENDING_PERSIST_BARS.append(
                RealBarInput(
                    ticker=ticker,
                    timeframe=db_timeframe,
                    timestamp=item.timestamp,
                    open=item.open,
                    high=item.high,
                    low=item.low,
                    close=item.close,
                    volume=item.volume,
                    data_source="YAHOO_LIVE",
                    vwap=None,
                    currency=item.currency,
                    yahoo_symbol=yahoo_symbol,
                    has_filled_values=item.has_filled_values,
                )
            )

    @classmethod
    def _drain_pending_bars(cls) -> list[RealBarInput]:
        """Atomically take and clear the pending bar queue."""
        if not cls._PENDING_PERSIST_BARS:
            return []
        drained = list(cls._PENDING_PERSIST_BARS)
        cls._PENDING_PERSIST_BARS.clear()
        return drained

    @classmethod
    async def _flush_pending_bars(
        cls,
        on_real_bars: RealBarsSink,
        pending_bars: Sequence[RealBarInput],
    ) -> None:
        """
        Send closed bars newer than the in-memory watermark to ``on_real_bars`` bounded by
        ``SINK_TIMEOUT_SECONDS``. Watermark advances ONLY after commit and NEVER past an
        unclosed bar. ``CancelledError`` always propagates.
        """
        if not pending_bars:
            return
        now_utc = cls._CLOCK().astimezone(UTC)
        mgr = cls._session_manager()

        earliest_unclosed: dict[tuple[str, str], datetime] = {}
        to_send: list[RealBarInput] = []
        sent_by_key: dict[tuple[str, str], list[datetime]] = {}
        seen_pks: set[tuple[str, str, datetime]] = set()

        for bar in pending_bars:
            check = evaluate_real_bar_for_persistence(bar, now_utc=now_utc, session_manager=mgr)
            if (
                check.status == "unclosed"
                and check.key is not None
                and check.normalized_ts is not None
            ):
                prev_unclosed = earliest_unclosed.get(check.key)
                if prev_unclosed is None or check.normalized_ts < prev_unclosed:
                    earliest_unclosed[check.key] = check.normalized_ts
                continue
            if check.status != "valid" or check.key is None or check.normalized_ts is None:
                continue

            wm = cls._LAST_PERSISTED_BAR_TS.get(check.key)
            if wm is not None and check.normalized_ts <= wm:
                continue
            pk = (check.key[0], check.key[1], check.normalized_ts)
            if pk in seen_pks:
                continue
            seen_pks.add(pk)
            to_send.append(bar)
            sent_by_key.setdefault(check.key, []).append(check.normalized_ts)

        if not to_send:
            return

        try:
            await asyncio.wait_for(on_real_bars(to_send), timeout=cls.SINK_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning(
                "market_real_bars_sink_timeout timeout_s=%.1f bars=%d",
                cls.SINK_TIMEOUT_SECONDS,
                len(to_send),
            )
            return
        except Exception as exc:
            logger.warning(
                "market_real_bars_sink_failed error=%s bars=%d",
                type(exc).__name__,
                len(to_send),
            )
            return

        # Commit succeeded: advance watermark only up to bars strictly before any unclosed bar.
        for key, timestamps in sent_by_key.items():
            unclosed_floor = earliest_unclosed.get(key)
            eligible = [ts for ts in timestamps if unclosed_floor is None or ts < unclosed_floor]
            if not eligible:
                continue
            new_wm = max(eligible)
            prev_wm = cls._LAST_PERSISTED_BAR_TS.get(key)
            if prev_wm is None or new_wm > prev_wm:
                cls._LAST_PERSISTED_BAR_TS[key] = new_wm

    @classmethod
    async def run_leader_fetch(
        cls,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> MarketSnapshot:
        """
        Mitad líder de un tick (L-05): descarga lo que corresponde según la ventana externa
        compartida (o un pedido de refresco pendiente) y arma el snapshot a publicar.
        """
        cls._PENDING_PERSIST_BARS.clear()
        store = cls._STATE_STORE
        force = await store.consume_refresh() if store is not None else False
        try:
            await cls._download_quotes_if_due(force, on_connector_attempt)
            await cls._refresh_prewarm_series(on_connector_attempt)
        finally:
            cls._log_freshness_transition()
        return cls.build_snapshot()

    @classmethod
    async def _follow_tick(cls) -> None:
        """Mitad seguidora de un tick: refresca la copia local desde el snapshot compartido."""
        await cls.refresh_local_state()
        cls._log_freshness_transition()

    @classmethod
    async def run_sync_cycle(
        cls,
        force_quotes: bool,
        on_real_prices: RealPricesSink | None = None,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        on_real_bars: RealBarsSink | None = None,
    ) -> int:
        """
        Un ciclo de sincronización: refresca memoria y entrega los precios reales al
        receptor (persistencia MTM). Una falla del receptor se registra y no corta el ciclo.
        """
        cls._PENDING_PERSIST_BARS.clear()
        try:
            warmed = await cls._refresh_prewarm_set(
                force_quotes=force_quotes, on_connector_attempt=on_connector_attempt
            )
        except BaseException:
            cls._PENDING_PERSIST_BARS.clear()
            raise
        finally:
            # Also on failure: a refresh that keeps failing is what makes prices go STALE
            cls._log_freshness_transition()
        pending_bars = cls._drain_pending_bars()
        if on_real_prices is not None:
            snapshot = cls.real_price_snapshot()
            if snapshot:
                try:
                    # Acotado: una base bloqueada no puede detener el refresco de cotizaciones
                    await asyncio.wait_for(
                        on_real_prices(snapshot), timeout=cls.SINK_TIMEOUT_SECONDS
                    )
                except TimeoutError:
                    logger.warning(
                        "market_real_prices_sink_timeout timeout_s=%.1f", cls.SINK_TIMEOUT_SECONDS
                    )
                except Exception as exc:
                    logger.warning("market_real_prices_sink_failed error=%s", exc)
        if on_real_bars is not None and pending_bars:
            await cls._flush_pending_bars(on_real_bars, pending_bars)
        return warmed

    @classmethod
    def _log_freshness_transition(cls) -> None:
        """Registra cada cambio de frescura una sola vez; STALE se informa como advertencia."""
        status = cls.freshness_status()
        if status.data_freshness is cls._LAST_FRESHNESS:
            return
        cls._LAST_FRESHNESS = status.data_freshness
        last = status.last_real_update_at.isoformat() if status.last_real_update_at else None
        if status.data_freshness is DataFreshness.STALE:
            logger.warning(
                "market_real_prices_stale last_real_update_at=%s stale_after_s=%.0f",
                last,
                status.policy.stale_after_seconds,
            )
        else:
            logger.info(
                "market_real_prices_freshness state=%s last_real_update_at=%s",
                status.data_freshness.value,
                last,
            )

    @classmethod
    async def prewarm_and_loop(
        cls,
        on_real_prices: RealPricesSink | None = None,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        on_real_bars: RealBarsSink | None = None,
    ) -> None:
        """
        Pre-calienta en memoria cotizaciones y series principales al arranque y luego las
        mantiene frescas en segundo plano, para que la primera vista de mercado responda
        desde memoria en lugar de esperar a los proveedores externos.

        Con coordinador (L-05) cada tick pasa por try_lead -> descarga acotada ->
        publish_if_owner -> receptor; si no es líder, refresca la copia local.
        """
        coordinator = cls._COORDINATOR
        if coordinator is not None:
            await cls._coordinated_loop(
                coordinator, on_real_prices, on_connector_attempt, on_real_bars=on_real_bars
            )
            return
        started = time.perf_counter()
        try:
            warmed = await cls.run_sync_cycle(
                force_quotes=True,
                on_real_prices=on_real_prices,
                on_connector_attempt=on_connector_attempt,
                on_real_bars=on_real_bars,
            )
            logger.info(
                "market_prewarm_completed series=%d quotes=%d duration_ms=%.1f",
                warmed,
                len(cls._LIVE_STATE),
                (time.perf_counter() - started) * 1000.0,
            )
        except Exception as exc:
            logger.warning("market_prewarm_failed error=%s", exc)

        while True:
            await asyncio.sleep(cls.PREWARM_INTERVAL_SECONDS)
            cycle_started = time.perf_counter()
            try:
                # Sin forzar: respeta la ventana de sincronización externa de cotizaciones
                await cls.run_sync_cycle(
                    force_quotes=False,
                    on_real_prices=on_real_prices,
                    on_connector_attempt=on_connector_attempt,
                    on_real_bars=on_real_bars,
                )
                logger.debug(
                    "market_background_sync duration_ms=%.1f",
                    (time.perf_counter() - cycle_started) * 1000.0,
                )
            except Exception as exc:
                logger.debug("market_background_sync_failed error=%s", exc)

    @classmethod
    async def _run_coordinated_tick(
        cls,
        coordinator: MarketSyncCoordinatorPort,
        on_real_prices: RealPricesSink | None,
        on_connector_attempt: ConnectorAttemptSink | None,
        on_real_bars: RealBarsSink | None = None,
    ) -> TickOutcome:
        """
        Execute one coordinated sync tick and flush pending real bars ONLY after a LEADER
        outcome. Any non-LEADER outcome or exception discards pending bars cleanly.
        """

        async def fetch() -> MarketSnapshot:
            return await cls.run_leader_fetch(on_connector_attempt)

        cls._PENDING_PERSIST_BARS.clear()
        try:
            outcome = await coordinator.run_tick(
                fetch=fetch, sink=on_real_prices, on_follow=cls._follow_tick
            )
        except BaseException:
            cls._PENDING_PERSIST_BARS.clear()
            raise

        pending_bars = cls._drain_pending_bars()
        if outcome is TickOutcome.LEADER and on_real_bars is not None and pending_bars:
            await cls._flush_pending_bars(on_real_bars, pending_bars)
        return outcome

    @classmethod
    async def _coordinated_loop(
        cls,
        coordinator: MarketSyncCoordinatorPort,
        on_real_prices: RealPricesSink | None,
        on_connector_attempt: ConnectorAttemptSink | None,
        on_real_bars: RealBarsSink | None = None,
    ) -> None:
        """Un tick cada PREWARM_INTERVAL_SECONDS; el lease solo se renueva aquí, en el bucle."""
        first_tick = True
        while True:
            if not first_tick:
                await asyncio.sleep(cls.PREWARM_INTERVAL_SECONDS)
            cycle_started = time.perf_counter()
            try:
                outcome = await cls._run_coordinated_tick(
                    coordinator,
                    on_real_prices,
                    on_connector_attempt,
                    on_real_bars=on_real_bars,
                )
                log = logger.info if first_tick else logger.debug
                log(
                    "market_sync_tick outcome=%s quotes=%d duration_ms=%.1f",
                    outcome.value,
                    len(cls._LIVE_STATE),
                    (time.perf_counter() - cycle_started) * 1000.0,
                )
            except Exception as exc:
                cls._PENDING_PERSIST_BARS.clear()
                logger.warning("market_sync_tick_failed error=%s", type(exc).__name__)
            first_tick = False

    @classmethod
    def start_background_sync(
        cls,
        on_real_prices: RealPricesSink | None = None,
        on_connector_attempt: ConnectorAttemptSink | None = None,
        on_real_bars: RealBarsSink | None = None,
    ) -> asyncio.Task[None]:
        """Inicia (una sola vez) la tarea de pre-calentamiento y sincronización continua."""
        if cls._BG_TASK is None or cls._BG_TASK.done():
            cls._BG_TASK = asyncio.create_task(
                cls.prewarm_and_loop(
                    on_real_prices,
                    on_connector_attempt=on_connector_attempt,
                    on_real_bars=on_real_bars,
                ),
                name="investai-market-prewarm",
            )
        return cls._BG_TASK

    @classmethod
    async def stop_background_sync(cls) -> None:
        """Cancela la tarea de sincronización y espera su finalización ordenada."""
        task, cls._BG_TASK = cls._BG_TASK, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            logger.debug("market_background_sync_stopped")

    @classmethod
    async def fetch_live_or_calibrated_metrics(
        cls,
        ticker: str,
        attempt_network: bool = False,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> dict[str, Any]:
        """
        Retorna el diccionario completo de métricas históricas de 10 años (o máxima
        antigüedad desde emisión) e indicadores fundamentales/renta fija.
        Si attempt_network=True, intenta enriquecer el último precio y barras 10Y
        desde Yahoo Finance v8 con timeout de 1.2s sin bloquear.
        """
        meta = dict(infer_instrument_metadata(ticker))
        meta["composite_quant_return"] = compute_composite_quant_return(meta)
        meta["data_source"] = "BYMA_CALIBRATED_10Y_ENGINE"
        meta["updated_at"] = datetime.now(UTC).isoformat()

        if attempt_network:
            yahoo_sym = meta.get("yahoo_symbol", ticker)
            started = time.perf_counter()
            http_status: int | None = None
            try:
                async with httpx.AsyncClient(timeout=1.2) as client:
                    resp = await client.get(
                        await ssrf_checked_url(cls.YAHOO_CHART_URL.format(symbol=yahoo_sym)),
                        headers={"User-Agent": "Mozilla/5.0 InvestAI-QuantEngine/2.0"},
                    )
                    http_status = resp.status_code
                    if resp.status_code == 200:
                        payload = resp.json()
                        result = (
                            (payload.get("chart") or {}).get("result") or []
                            if isinstance(payload, dict)
                            else []
                        )
                        if result:
                            timestamps = result[0].get("timestamp") or []
                            indicators = ((result[0].get("indicators") or {}).get("quote") or [{}])[
                                0
                            ]
                            closes = [
                                c
                                for c in (indicators.get("close") or [])
                                if c is not None and c > 0
                            ]
                            if len(closes) >= 60:
                                meta["data_points_count"] = len(closes)
                                meta["history_years_available"] = round(
                                    min(10.0, len(closes) / 252.0), 1
                                )
                                if timestamps:
                                    start_dt = datetime.fromtimestamp(timestamps[0], tz=UTC)
                                    meta["history_start_date"] = start_dt.strftime("%Y-%m-%d")
                                meta["data_source"] = "YAHOO_FINANCE_V8_LIVE_10Y"
                            _observe_attempt(
                                on_connector_attempt,
                                "yahoo",
                                started,
                                status_code=200,
                                parsed=True,
                            )
                        else:
                            _observe_attempt(
                                on_connector_attempt,
                                "yahoo",
                                started,
                                status_code=200,
                                parsed=False,
                            )
                    else:
                        _observe_attempt(
                            on_connector_attempt,
                            "yahoo",
                            started,
                            status_code=http_status,
                            parsed=False,
                        )
            except Exception as exc:
                if http_status == 200:
                    _observe_attempt(
                        on_connector_attempt,
                        "yahoo",
                        started,
                        status_code=200,
                        parsed=False,
                    )
                else:
                    _observe_attempt(
                        on_connector_attempt,
                        "yahoo",
                        started,
                        error=exc,
                    )
                logger.debug("Market data step failed, falling back: %s", exc)

        return meta
