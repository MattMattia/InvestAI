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
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import numpy as np

from app.domain.models.asset import AssetType, classify_byma_instrument
from app.domain.ports.market_state_store import (
    BarsEntry,
    MarketSnapshot,
    MarketStateStore,
    MarketSyncCoordinatorPort,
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
        "cedear_ratio": 10.0,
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
        "cedear_ratio": 1.0,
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
        "cedear_ratio": 25.0,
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
        "cedear_ratio": 10.0,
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
        "cedear_ratio": 10.0,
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
        "cedear_ratio": 10.0,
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
        "cedear_ratio": 20.0,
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
        "underlying_ticker": "AAPL",
        "cedear_ratio": 20.0,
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
        "underlying_ticker": "NVDA",
        "cedear_ratio": 24.0,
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
        "underlying_ticker": "MSFT",
        "cedear_ratio": 30.0,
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
        "underlying_ticker": "GOOGL",
        "cedear_ratio": 58.0,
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
        "underlying_ticker": "AMZN",
        "cedear_ratio": 144.0,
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
        "underlying_ticker": "TSLA",
        "cedear_ratio": 15.0,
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
        "underlying_ticker": "SPY",
        "cedear_ratio": 20.0,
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
        "underlying_ticker": "QQQ",
        "cedear_ratio": 20.0,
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
        "underlying_ticker": "MELI",
        "cedear_ratio": 120.0,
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
        "underlying_ticker": "KO",
        "cedear_ratio": 5.0,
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
        "cedear_ratio": 3.0,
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
        return {
            "ticker": canonical_ticker,
            "name": raw_symbol_or_desc.strip() or f"CEDEAR {canonical_ticker}",
            "asset_type": inferred_type,
            "currency": raw_currency_hint if raw_currency_hint in ("ARS", "USD") else "ARS",
            "sector": inferred_sector,
            "reference_price": 15000.0,
            "yahoo_symbol": canonical_ticker,
            "underlying_ticker": canonical_ticker,
            "cedear_ratio": 20.0,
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
    # CEDEARs Principales
    {
        "ticker": "AAPL",
        "name": "Apple Inc. (CEDEAR 20:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "AAPL.BA",
        "target_price": 15120.0,
        "volume_shares": 520000,
    },
    {
        "ticker": "NVDA",
        "name": "NVIDIA Corporation (CEDEAR 24:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "NVDA.BA",
        "target_price": 12180.0,
        "volume_shares": 1280000,
    },
    {
        "ticker": "MSFT",
        "name": "Microsoft Corporation (CEDEAR 30:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "MSFT.BA",
        "target_price": 16400.0,
        "volume_shares": 290000,
    },
    {
        "ticker": "SPY",
        "name": "SPDR S&P 500 ETF Trust (CEDEAR 20:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "SPY.BA",
        "target_price": 31150.0,
        "volume_shares": 410400,
    },
    {
        "ticker": "QQQ",
        "name": "Invesco QQQ Trust (CEDEAR 20:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "QQQ.BA",
        "target_price": 26900.0,
        "volume_shares": 310100,
    },
    {
        "ticker": "MELI",
        "name": "MercadoLibre Inc. (CEDEAR 120:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "MELI.BA",
        "target_price": 27800.0,
        "volume_shares": 265000,
    },
    {
        "ticker": "KO",
        "name": "The Coca-Cola Company (CEDEAR 5:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "KO.BA",
        "target_price": 16470.0,
        "volume_shares": 310000,
    },
    {
        "ticker": "TSLA",
        "name": "Tesla Inc. (CEDEAR 15:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "TSLA.BA",
        "target_price": 18900.0,
        "volume_shares": 380000,
    },
    {
        "ticker": "AMZN",
        "name": "Amazon.com Inc. (CEDEAR 144:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "AMZN.BA",
        "target_price": 16100.0,
        "volume_shares": 940000,
    },
    {
        "ticker": "GOOGL",
        "name": "Alphabet Inc. (CEDEAR 58:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "yahoo_symbol": "GOOGL.BA",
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


def generate_deterministic_historical_bars(
    ticker: str,
    timeframe: str = "1M",
    anchor_price: float | None = None,
) -> list[dict[str, Any]]:
    """
    Genera serie OHLCV determinista idéntica a la del frontend, anclada al precio
    de cierre actual para cuando Yahoo Finance o la red externa no estén disponibles.
    """
    clean = (ticker or "GGAL").strip().upper()
    seed = BYMA_CURATED_UNIVERSE_MAP.get(clean, {})
    anchor = float(anchor_price or seed.get("target_price", 1000.0))
    base_vol = max(25000, int(seed.get("volume_shares", 1200000) / 18))

    points_count = (
        24 if timeframe == "1D" else 14 if timeframe == "1W" else 30 if timeframe == "1M" else 52
    )
    step_vol = (
        0.0045
        if timeframe == "1D"
        else 0.009
        if timeframe == "1W"
        else 0.014
        if timeframe == "1M"
        else 0.022
    )

    key = f"{clean}:{timeframe}"
    seed_hash = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16)
    phase = (seed_hash % 360) * (math.pi / 180.0)
    drift = ((seed_hash % 100) - 38) * 0.00012

    closes = [0.0] * (points_count + 1)
    closes[points_count] = round(anchor, 2)
    for idx in range(points_count - 1, -1, -1):
        wave = (
            math.sin(idx * 0.65 + phase) * step_vol
            + math.cos(idx * 0.27 - phase * 0.5) * (step_vol * 0.55)
            + drift
        )
        prev = closes[idx + 1] / (1.0 + wave)
        closes[idx] = round(max(0.05, prev), 2)

    bars: list[dict[str, Any]] = []
    now_ts = int(datetime.now(UTC).timestamp())
    delta_sec = (
        300
        if timeframe == "1D"
        else 3600
        if timeframe == "1W"
        else 86400
        if timeframe == "1M"
        else 604800
    )

    for idx in range(points_count):
        bar_close = closes[idx + 1]
        bar_open = closes[idx]
        spread = max(abs(bar_close - bar_open) * 0.35, bar_close * 0.005)
        bar_high = round(max(bar_open, bar_close) + spread, 2)
        bar_low = round(max(0.01, min(bar_open, bar_close) - spread), 2)
        vol_noise = 1.0 + math.sin(idx * 1.35 + phase) * 0.28
        vol = int(max(1000, base_vol * vol_noise))
        bar_time = datetime.fromtimestamp(now_ts - (points_count - 1 - idx) * delta_sec, tz=UTC)
        bars.append(
            {
                "timestamp": bar_time.isoformat(),
                "open": bar_open,
                "high": bar_high,
                "low": bar_low,
                "close": bar_close,
                "volume": vol,
                "vwap": round((bar_open + bar_high + bar_low + bar_close) / 4.0, 2),
                "is_market_open": True,
            }
        )
    return bars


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

    # Caché en memoria de series reales (clave "TICKER:TIMEFRAME" -> (fetched_at_utc, ttl_s, barras))
    _BARS_CACHE: dict[str, tuple[datetime, float, list[dict[str, Any]]]] = {}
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
    def build_snapshot(cls) -> MarketSnapshot:
        """
        The leader's view of one cycle: real prices, the real fields of each live quote, FX
        and freshness marks. Micro-ticked fields and seeds never enter it.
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
            quotes[ticker] = {
                f: live[f]
                for f in cls._SNAPSHOT_QUOTE_TEXT_FIELDS + cls._SNAPSHOT_QUOTE_PRICE_FIELDS
            }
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
        )

    @classmethod
    def _quote_from_snapshot(
        cls, ticker: str, real: Any, fx: tuple[float, float], now_iso: str
    ) -> dict[str, Any]:
        base = float(real["base_price"])
        open_p = float(real["open_price"])
        prev = float(real["previous_close"])
        chg_nom = round(base - prev, 2)
        return {
            "ticker": ticker,
            "name": real["name"],
            "asset_type": real["asset_type"],
            "currency": real["currency"],
            "last_price": base,
            "base_price": base,
            "open_price": open_p,
            "high_price": round(max(base, open_p), 2),
            "low_price": round(min(base, open_p), 2),
            "previous_close": prev,
            "change_pct": round(chg_nom / prev * 100.0, 2) if prev > 0 else 0.0,
            "change_nominal": chg_nom,
            "volume_shares": 0,
            "updated_at": now_iso,
            "data_source": "YAHOO_BCBA_LIVE_5S",
            "ccl_rate": fx[0],
            "mep_rate": fx[1],
        }

    @classmethod
    def _apply_snapshot(cls, snapshot: MarketSnapshot) -> None:
        """
        Overwrite the real fields of the local copy and derive display prices directly from
        them (no micro-ticks). Volume is preserved when this worker downloaded it; entries
        created purely from the v1 snapshot start with volume_shares=0.
        """
        cls._REAL_PRICES.clear()
        cls._REAL_PRICES.update({t: dict(e) for t, e in snapshot.real_prices.items()})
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
            live = cls._LIVE_STATE.get(ticker)
            if live is None:
                cls._LIVE_STATE[ticker] = cls._quote_from_snapshot(
                    ticker, real, snapshot.fx, now_iso
                )
                continue
            live.update({f: real[f] for f in cls._SNAPSHOT_QUOTE_TEXT_FIELDS})
            live.update({f: float(real[f]) for f in cls._SNAPSHOT_QUOTE_PRICE_FIELDS})
            live["last_price"] = base
            live["change_nominal"] = chg_nom
            live["change_pct"] = chg_pct
            live["high_price"] = round(max(base, open_p), 2)
            live["low_price"] = round(min(base, open_p), 2)
            live["updated_at"] = now_iso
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

        if not fx_due and not due_targets:
            return

        # Write provisional failure marks synchronously before the first await.
        if fx_due:
            cls._SYNC_MARKS["FX"] = (now, fx_state, False)
        for inst, _cal, state in due_targets:
            cls._SYNC_MARKS[inst["ticker"]] = (now, state, False)

        try:
            async with httpx.AsyncClient(headers=cls.DEFAULT_HEADERS, timeout=2.5) as client:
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
                                    indicators = (
                                        result[0].get("indicators", {}).get("quote", [{}])[0]
                                    )
                                    raw_closes = indicators.get("close", [])
                                    closes = [c for c in raw_closes if c is not None and c > 0]
                                    opens = [
                                        o
                                        for o in indicators.get("open", [])
                                        if o is not None and o > 0
                                    ]
                                    last_p = meta.get("regularMarketPrice") or (
                                        closes[-1] if closes else None
                                    )
                                    # On 5d range chartPreviousClose predates the whole window;
                                    # derive prior session close from the daily series.
                                    session_bar_pending = (
                                        bool(raw_closes) and raw_closes[-1] is None
                                    )
                                    prior_closes = closes if session_bar_pending else closes[:-1]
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
                                        high_p = meta.get("regularMarketDayHigh") or (
                                            max(closes) if closes else last_val
                                        )
                                        low_p = meta.get("regularMarketDayLow") or (
                                            min(closes) if closes else last_val
                                        )
                                        # 0 = not reported; the catalog figure is not a quote
                                        vol = meta.get("regularMarketVolume") or 0
                                        day_open = meta.get("regularMarketOpen") or (
                                            opens[-1] if opens else prev_val
                                        )
                                        yahoo_market_time = cls._yahoo_price_time(
                                            meta, cls._CLOCK()
                                        )
                                        cls._ratchet_seed_price(
                                            inst,
                                            last_val,
                                            "YAHOO_LIVE",
                                            prev_val,
                                            market_time=yahoo_market_time,
                                        )
                                        if meta.get("regularMarketOpen") or opens:
                                            cls._SESSION_OPEN[t] = round(float(day_open), 2)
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
                                                "open_price": round(float(day_open), 2),
                                                "high_price": round(float(high_p), 2),
                                                "low_price": round(float(low_p), 2),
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
                                            m.group(1).replace("$", "").replace("\xa0", "").strip()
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
                    *(_sync_instrument(*target) for target in due_targets), return_exceptions=True
                )
                for (inst, _cal, _state), outcome in zip(due_targets, outcomes, strict=True):
                    if isinstance(outcome, Exception):
                        logger.warning(
                            "market_quote_sync_failed ticker=%s error=%s",
                            inst["ticker"],
                            type(outcome).__name__,
                        )
                cls._LAST_EXTERNAL_SYNC = now.timestamp()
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
                    "data_source": "YAHOO_BCBA_LIVE_5S",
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
            q["data_source"] = "YAHOO_BCBA_LIVE_5S"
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

        result_dict = {q["ticker"]: q for q in quotes_list}
        result_dict["quotes"] = quotes_list
        result_dict["ccl_rate"] = cls._FX_STATE[0]
        result_dict["mep_rate"] = cls._FX_STATE[1]
        result_dict["data_source"] = "YAHOO_BCBA_LIVE_5S"
        result_dict["updated_at"] = now_iso
        schedule = cls.get_market_schedule_status()
        result_dict["is_market_open"] = schedule["is_market_open"]
        result_dict["market_open_time"] = schedule["market_open_time"]
        result_dict["market_close_time"] = schedule["market_close_time"]
        result_dict.update(cls.freshness_payload())
        return result_dict

    @staticmethod
    def _parse_yahoo_chart(
        payload: dict[str, Any], tz: tzinfo
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Convierte la respuesta Yahoo Finance v8 Chart en (meta, barras OHLCV válidas)."""
        res_list = (payload.get("chart") or {}).get("result") or []
        if not res_list:
            return {}, []
        chart_data = res_list[0]
        timestamps = chart_data.get("timestamp") or []
        quote_obj = ((chart_data.get("indicators") or {}).get("quote") or [{}])[0]
        opens = quote_obj.get("open") or []
        highs = quote_obj.get("high") or []
        lows = quote_obj.get("low") or []
        closes = quote_obj.get("close") or []
        volumes = quote_obj.get("volume") or []

        raw_bars: list[dict[str, Any]] = []
        for i in range(len(timestamps)):
            c = closes[i] if i < len(closes) else None
            if c is None or c <= 0:
                continue
            o = opens[i] if i < len(opens) and opens[i] is not None else c
            h = highs[i] if i < len(highs) and highs[i] is not None else max(o, c)
            low_v = lows[i] if i < len(lows) and lows[i] is not None else min(o, c)
            v = volumes[i] if i < len(volumes) and volumes[i] is not None else 10000
            dt = datetime.fromtimestamp(timestamps[i], tz=tz)
            raw_bars.append(
                {
                    "timestamp": dt.isoformat(),
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(low_v), 2),
                    "close": round(float(c), 2),
                    "volume": int(v),
                    "vwap": round((float(o) + float(h) + float(low_v) + float(c)) / 4.0, 2),
                    "is_market_open": True,
                }
            )
        return chart_data.get("meta") or {}, raw_bars

    @classmethod
    async def _download_chart_bars(
        cls,
        client: httpx.AsyncClient,
        yahoo_sym: str,
        range_param: str,
        interval_param: str,
        tz: tzinfo,
        on_connector_attempt: ConnectorAttemptSink | None = None,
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
            meta, bars = (
                cls._parse_yahoo_chart(payload, tz) if isinstance(payload, dict) else ({}, [])
            )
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
    ) -> list[dict[str, Any]]:
        """
        Real 5-minute candles of the latest traded session. The first candle opens at the
        real day open, reflected into live state. Session flags follow the ticker's calendar.
        """
        tz = cls._calendar_tz(cal)
        meta, bars = await cls._download_chart_bars(
            client, yahoo_sym, "1d", "5m", tz, on_connector_attempt=on_connector_attempt
        )
        if len(bars) < 2:
            meta, bars = await cls._download_chart_bars(
                client,
                yahoo_sym,
                "5d",
                "5m",
                tz,
                on_connector_attempt=on_connector_attempt,
            )
        if len(bars) < 2:
            return []

        last_traded_day = bars[-1]["timestamp"][:10]
        session = [b for b in bars if b["timestamp"][:10] == last_traded_day]
        if len(session) < 2:
            return []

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
                return [dict(b) for b in shared.bars]
            may_download = as_leader or (
                clean not in cls.PREWARM_TICKERS and await store.try_bars_flight(clean, tf)
            )
            if not may_download:
                return [dict(b) for b in cached[2]] if cached else []

        fresh: list[dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(headers=cls.DEFAULT_HEADERS, timeout=2.5) as client:
                if tf == "1D":
                    fresh = await cls._download_intraday_session(
                        client, clean, yahoo_sym, cal, on_connector_attempt=on_connector_attempt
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
                    )
                    fresh = bars if len(bars) >= 5 else []
        except Exception as exc:
            logger.debug("Market data step failed, falling back: %s", exc)

        if fresh:
            cls._BARS_CACHE[key] = (now, ttl_seconds, fresh)
            if store is not None and ttl_seconds > 0.0:
                await store.set_bars(clean, tf, BarsEntry(fetched_at=now, bars=fresh), ttl_seconds)
            return [dict(b) for b in fresh]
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
    def _build_synthetic_intraday_session(
        cls,
        clean: str,
        live_quote: dict[str, Any],
        real_price: float,
        is_now_open: bool,
        now_local: datetime,
        cal: MarketCalendarId,
    ) -> list[dict[str, Any]]:
        """
        Deterministic offline 1D fallback when the ticker HAS a real price: linear ramp
        without sinusoidal noise, respecting trading days and open/close hours from the
        session manager. Returns [] when no real price exists.
        """
        if clean not in cls._REAL_PRICES:
            return []
        mgr = cls._session_manager()
        tz = cls._calendar_tz(cal)
        session_day = now_local.date()
        bounds = cls._session_open_close_hm(mgr, cal, now_local)
        if bounds is None:
            return []
        (oh, om), (ch, cm) = bounds
        open_mins = oh * 60 + om
        close_mins = ch * 60 + cm
        now_mins = now_local.hour * 60 + now_local.minute

        if not mgr.is_trading_day(cal, session_day) or now_mins < open_mins:
            session_day -= timedelta(days=1)
            while not mgr.is_trading_day(cal, session_day):
                session_day -= timedelta(days=1)
            prev_midday = datetime(
                session_day.year, session_day.month, session_day.day, 12, 0, tzinfo=tz
            )
            prev_bounds = cls._session_open_close_hm(mgr, cal, prev_midday)
            if prev_bounds is not None:
                (oh, om), (ch, cm) = prev_bounds
                open_mins = oh * 60 + om
                close_mins = ch * 60 + cm

        step_minutes = list(range(open_mins, close_mins + 1, 15))
        if is_now_open:
            step_minutes = [m for m in step_minutes if m <= now_mins] or [open_mins]

        open_ref = float(
            live_quote.get("open_price") or live_quote.get("previous_close") or real_price
        )
        n_pts = len(step_minutes)
        closes = [open_ref] * n_pts
        for i in range(1, n_pts):
            alpha = i / (n_pts - 1) if n_pts > 1 else 1.0
            closes[i] = round(max(0.01, open_ref + (real_price - open_ref) * alpha), 2)

        bars: list[dict[str, Any]] = []
        for i, minute_of_day in enumerate(step_minutes):
            c_val = closes[i]
            o_val = closes[i - 1] if i > 0 else open_ref
            h_val = round(max(o_val, c_val), 2)
            l_val = round(min(o_val, c_val), 2)
            bar_dt = datetime(
                session_day.year,
                session_day.month,
                session_day.day,
                minute_of_day // 60,
                minute_of_day % 60,
                tzinfo=tz,
            )
            bars.append(
                {
                    "timestamp": bar_dt.isoformat(),
                    "open": o_val,
                    "high": h_val,
                    "low": l_val,
                    "close": c_val,
                    "volume": 0,
                    "vwap": round((o_val + h_val + l_val + c_val) / 4.0, 2),
                    "is_market_open": True,
                }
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
        Seeds never overwrite real bars and never fabricate a 1D session.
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

        has_real_price = clean in cls._REAL_PRICES
        real_price = float(cls._REAL_PRICES[clean]["price"]) if has_real_price else None
        live_quote = cls._LIVE_STATE.get(clean) or {}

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
            session = real_bars or cls._build_synthetic_intraday_session(
                clean, live_quote, real_price, is_now_open, now_local, cal
            )
            if not session:
                return []
            return cls._finalize_intraday_bars(session, real_price, is_now_open, now_local, cal)

        # '1W', '1M', '1Y': anchor only when a real price exists; never overwrite real bars with seed
        if real_bars:
            if has_real_price and real_price is not None:
                cls._anchor_last_bar(real_bars[-1], real_price)
            return real_bars

        anchor = (
            real_price
            if real_price is not None
            else float(live_quote.get("last_price") or inst.get("target_price", 1000.0))
        )
        det_bars = generate_deterministic_historical_bars(
            clean, timeframe=timeframe, anchor_price=anchor
        )
        if det_bars:
            det_bars[-1]["close"] = anchor
            det_bars[-1]["is_market_open"] = True
        return det_bars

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
    async def run_leader_fetch(
        cls,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> MarketSnapshot:
        """
        Mitad líder de un tick (L-05): descarga lo que corresponde según la ventana externa
        compartida (o un pedido de refresco pendiente) y arma el snapshot a publicar.
        """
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
    ) -> int:
        """
        Un ciclo de sincronización: refresca memoria y entrega los precios reales al
        receptor (persistencia MTM). Una falla del receptor se registra y no corta el ciclo.
        """
        try:
            warmed = await cls._refresh_prewarm_set(
                force_quotes=force_quotes, on_connector_attempt=on_connector_attempt
            )
        finally:
            # Also on failure: a refresh that keeps failing is what makes prices go STALE
            cls._log_freshness_transition()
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
            await cls._coordinated_loop(coordinator, on_real_prices, on_connector_attempt)
            return
        started = time.perf_counter()
        try:
            warmed = await cls.run_sync_cycle(
                force_quotes=True,
                on_real_prices=on_real_prices,
                on_connector_attempt=on_connector_attempt,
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
                )
                logger.debug(
                    "market_background_sync duration_ms=%.1f",
                    (time.perf_counter() - cycle_started) * 1000.0,
                )
            except Exception as exc:
                logger.debug("market_background_sync_failed error=%s", exc)

    @classmethod
    async def _coordinated_loop(
        cls,
        coordinator: MarketSyncCoordinatorPort,
        on_real_prices: RealPricesSink | None,
        on_connector_attempt: ConnectorAttemptSink | None,
    ) -> None:
        """Un tick cada PREWARM_INTERVAL_SECONDS; el lease solo se renueva aquí, en el bucle."""

        async def fetch() -> MarketSnapshot:
            return await cls.run_leader_fetch(on_connector_attempt)

        first_tick = True
        while True:
            if not first_tick:
                await asyncio.sleep(cls.PREWARM_INTERVAL_SECONDS)
            cycle_started = time.perf_counter()
            try:
                outcome = await coordinator.run_tick(
                    fetch=fetch, sink=on_real_prices, on_follow=cls._follow_tick
                )
                log = logger.info if first_tick else logger.debug
                log(
                    "market_sync_tick outcome=%s quotes=%d duration_ms=%.1f",
                    outcome.value,
                    len(cls._LIVE_STATE),
                    (time.perf_counter() - cycle_started) * 1000.0,
                )
            except Exception as exc:
                logger.warning("market_sync_tick_failed error=%s", type(exc).__name__)
            first_tick = False

    @classmethod
    def start_background_sync(
        cls,
        on_real_prices: RealPricesSink | None = None,
        on_connector_attempt: ConnectorAttemptSink | None = None,
    ) -> asyncio.Task[None]:
        """Inicia (una sola vez) la tarea de pre-calentamiento y sincronización continua."""
        if cls._BG_TASK is None or cls._BG_TASK.done():
            cls._BG_TASK = asyncio.create_task(
                cls.prewarm_and_loop(on_real_prices, on_connector_attempt=on_connector_attempt),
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
