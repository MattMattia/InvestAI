"""
Unit and property-based tests for CEDEAR catalog & CedearOvernightGapCalculator (L-09, Tanda 2).

Covers Spec 02 §2.1, §2.2 and Criteria 1-6 (pure Domain Layer 1, zero I/O or global state).
"""

from __future__ import annotations

import ast
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.domain.services.cedear_catalog import CEDEAR_SPECS, CedearSpec, get_cedear_spec
from app.domain.services.cedear_overnight_gap import (
    CedearGapReason,
    CedearOvernightGapCalculator,
    CedearOvernightGapResult,
)
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.market_data_provider import (
    BYMA_CURATED_UNIVERSE_CATALOG,
    CALIBRATED_10Y_METRICS_CATALOG,
    infer_instrument_metadata,
)
from app.domain.services.session_manager import ART_TZ, ET_TZ, SessionState
from app.schemas.market_data import AssetFundamentalQuantMetricsDTO
from hypothesis import given, settings
from hypothesis import strategies as st

from scripts.seed_smoke_test import DEMO_ASSETS

pytestmark = pytest.mark.unit

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_MIGRATION_008_PATH = _BACKEND_DIR / "alembic" / "versions" / "008_timescaledb_bars_assets.py"

# Regular EST winter Tuesday: 2026-12-22 closes at 18:00 ART = 21:00 UTC
_TUE_SESSION = date(2026, 12, 22)
_TUE_BYMA_CLOSE_UTC = datetime(2026, 12, 22, 21, 0, tzinfo=UTC)
_TUE_BYMA_OBS_VALID = _TUE_BYMA_CLOSE_UTC + timedelta(minutes=20)
_TUE_POST_NOW_UTC = datetime(2026, 12, 22, 23, 0, tzinfo=UTC)  # 18:00 ET (POST_MARKET), 20:00 ART
_TUE_US_MT_UTC = datetime(2026, 12, 22, 22, 55, tzinfo=UTC)  # 17:55 ET (POST_MARKET)
_TUE_US_OBS_UTC = datetime(2026, 12, 22, 22, 59, tzinfo=UTC)
_TUE_CCL_OBS_UTC = datetime(2026, 12, 22, 22, 58, tzinfo=UTC)


def _calc() -> CedearOvernightGapCalculator:
    return CedearOvernightGapCalculator(freshness_policy=FreshnessPolicy(90.0, 600.0))


def _assert_null_gap(res: CedearOvernightGapResult, expected_reason: CedearGapReason) -> None:
    assert res.gap_reason is expected_reason
    assert res.theoretical_price_ars is None
    assert res.gap_nominal_ars is None
    assert res.gap_pct is None
    assert res.informational_only is True


# ---------------------------------------------------------------------------
# §2.1 Single source of truth, catalog parity, ADR separation, no invented 20
# ---------------------------------------------------------------------------


def test_cedear_modules_have_no_forbidden_imports() -> None:
    """Layer 1 purity: cedear_catalog and cedear_overnight_gap never import infra/HTTP/provider."""
    forbidden = ("market_data_provider", "httpx", "sqlalchemy", "fastapi", "redis", "app.models")
    for rel in (
        "app/domain/services/cedear_catalog.py",
        "app/domain/services/cedear_overnight_gap.py",
    ):
        tree = ast.parse((_BACKEND_DIR / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(f in alias.name for f in forbidden), (
                        f"{rel} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not any(f in mod for f in forbidden), f"{rel} imports from {mod}"


def test_cedear_specs_catalog_seed_and_migration_008_match_exactly() -> None:
    """CEDEAR_SPECS, CALIBRATED_10Y, BYMA_CURATED_UNIVERSE, seed, and migration 008 agree."""
    expected_tickers = {
        "AAPL",
        "NVDA",
        "MSFT",
        "SPY",
        "QQQ",
        "MELI",
        "KO",
        "TSLA",
        "AMZN",
        "GOOGL",
    }
    assert set(CEDEAR_SPECS.keys()) == expected_tickers

    # Verify immutability of MappingProxyType and CedearSpec
    with pytest.raises(TypeError):
        CEDEAR_SPECS["AAPL"] = CEDEAR_SPECS["AAPL"]  # type: ignore[index]
    with pytest.raises(AttributeError):
        CEDEAR_SPECS["AAPL"].ratio = Decimal("99")  # type: ignore[misc]

    # Parse migration 008 AST: must NOT import app.* and its frozen literal must match CEDEAR_SPECS
    tree = ast.parse(_MIGRATION_008_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app."), f"008 imports {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("app."), f"008 imports from {node.module}"

    mig_cedears: dict[str, tuple[str, str]] | None = None
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "_CONFIRMED_CEDEARS"
            and node.value is not None
        ):
            mig_cedears = ast.literal_eval(node.value)
    assert mig_cedears is not None
    assert set(mig_cedears.keys()) == expected_tickers

    universe_by_ticker = {item["ticker"]: item for item in BYMA_CURATED_UNIVERSE_CATALOG}
    seed_by_ticker = {item["ticker"]: item for item in DEMO_ASSETS}

    for ticker, spec in CEDEAR_SPECS.items():
        assert isinstance(spec.ratio, Decimal)
        assert spec.is_confirmed is True
        assert spec.verified_at == date(2026, 12, 22)
        assert get_cedear_spec(ticker.lower()) == spec

        # Migration 008 frozen literal
        mig_ratio_str, mig_underlying = mig_cedears[ticker]
        assert Decimal(mig_ratio_str) == spec.ratio
        assert mig_underlying == spec.underlying_ticker

        # CALIBRATED_10Y_METRICS_CATALOG
        cal = CALIBRATED_10Y_METRICS_CATALOG[ticker]
        assert Decimal(str(cal["cedear_ratio"])) == spec.ratio
        assert cal["underlying_ticker"] == spec.underlying_ticker

        # BYMA_CURATED_UNIVERSE_CATALOG
        uni = universe_by_ticker[ticker]
        assert Decimal(str(uni["cedear_ratio"])) == spec.ratio
        assert uni["underlying_ticker"] == spec.underlying_ticker
        assert (
            f"({int(spec.ratio)}:1)" in uni["name"] or f"CEDEAR {int(spec.ratio)}:1" in uni["name"]
        )

        # seed_smoke_test.DEMO_ASSETS
        seed_row = seed_by_ticker[ticker]
        assert seed_row["cedear_ratio"] == spec.ratio
        assert seed_row["underlying_ticker"] == spec.underlying_ticker
        assert f"CEDEAR {int(spec.ratio)}:1" in seed_row["name"]


def test_local_adr_stocks_use_adr_ratio_and_never_cedear_ratio() -> None:
    adr_stocks = {
        "GGAL": 10.0,
        "YPFD": 1.0,
        "PAMP": 25.0,
        "BMA": 10.0,
        "CRES": 10.0,
        "CEPU": 10.0,
        "EDN": 20.0,
    }
    for ticker, expected_adr in adr_stocks.items():
        entry = CALIBRATED_10Y_METRICS_CATALOG[ticker]
        assert entry.get("cedear_ratio") is None
        assert entry.get("adr_ratio") == expected_adr
        dto = AssetFundamentalQuantMetricsDTO(ticker=ticker, composite_quant_return=0.15, **entry)
        assert dto.cedear_ratio is None
        assert dto.adr_ratio == expected_adr


def test_infer_instrument_metadata_returns_none_ratio_outside_cedear_specs() -> None:
    meta_unknown = infer_instrument_metadata("CEDEAR META")
    assert meta_unknown["asset_type"] == "CEDEAR"
    assert meta_unknown["cedear_ratio"] is None

    meta_vista = infer_instrument_metadata("VISTA")
    assert meta_vista["cedear_ratio"] is None

    meta_spy = infer_instrument_metadata("SPY")
    assert meta_spy["cedear_ratio"] == 60.0


# ---------------------------------------------------------------------------
# Criterion 1: Exact Decimal parity across all 10 confirmed CEDEARs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ticker", "us_price", "ccl", "byma_close", "exp_theo", "exp_nom", "exp_pct"),
    [
        ("NVDA", "141.83", "1751.30", "10370.00", "10349.45", "-20.55", "-0.20"),
        ("SPY", "740.23", "1751.30", "21680.00", "21606.08", "-73.92", "-0.34"),
        ("AAPL", "345.67", "1751.30", "30320.00", "30268.59", "-51.41", "-0.17"),
        ("MSFT", "466.63", "1751.30", "27300.00", "27240.30", "-59.70", "-0.22"),
        ("QQQ", "680.84", "1751.30", "59750.00", "59617.75", "-132.25", "-0.22"),
        ("MELI", "1529.80", "1751.30", "22410.00", "22326.16", "-83.84", "-0.37"),
        ("KO", "94.07", "1751.30", "33080.00", "32948.96", "-131.04", "-0.40"),
        ("TSLA", "393.52", "1751.30", "46100.00", "45944.77", "-155.23", "-0.34"),
        ("AMZN", "274.21", "1751.30", "3332.50", "3334.89", "2.39", "0.07"),
        ("GOOGL", "292.91", "1751.30", "8900.00", "8844.37", "-55.63", "-0.63"),
    ],
)
def test_exact_decimal_parity_for_all_ten_confirmed_cedears(
    ticker: str,
    us_price: str,
    ccl: str,
    byma_close: str,
    exp_theo: str,
    exp_nom: str,
    exp_pct: str,
) -> None:
    calc = _calc()
    res = calc.calculate(
        ticker=ticker,
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=Decimal(byma_close),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal(ccl),
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=Decimal(us_price),
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )
    assert res.gap_reason is None
    assert res.theoretical_price_ars == Decimal(exp_theo)
    assert res.gap_nominal_ars == Decimal(exp_nom)
    assert res.gap_pct == Decimal(exp_pct)
    assert res.theoretical_currency == "ARS"
    assert res.us_currency == "USD"
    assert res.informational_only is True
    assert res.us_price_session is SessionState.POST_MARKET
    assert res.us_current_session is SessionState.POST_MARKET
    assert res.overnight_source_available is True
    assert res.ccl_source == "DOLARAPI_CCL"


def test_gap_pct_uses_unrounded_theoretical_exact_not_rounded_display() -> None:
    """Verify gap_pct is computed from exact unrounded theoretical price."""
    # Choose values where rounded theoretical_price_ars gives a different gap_pct than exact:
    # ratio=3 (via spec_override), us=10.00, ccl=10.00 -> exact=33.333333..., rounded=33.33
    # byma_close = 33.33 -> exact diff = +0.003333..., exact gap_pct = +0.01000...% -> +0.01%
    # If rounded (33.33) were used, diff would be 0.00 -> 0.00%!
    spec = CedearSpec(
        ticker="TEST",
        underlying_ticker="TEST",
        ratio=Decimal("3"),
        verified_at=date(2026, 12, 22),
        source_label="TEST",
        is_confirmed=True,
    )
    res = _calc().calculate(
        ticker="TEST",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=Decimal("33.33"),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal("10.00"),
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=Decimal("10.00"),
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
        spec_override=spec,
    )
    assert res.gap_reason is None
    assert res.theoretical_price_ars == Decimal("33.33")
    assert res.gap_pct == Decimal("0.01")


# ---------------------------------------------------------------------------
# Criteria 2, 3, 4, 5, 6: Every gap_reason, precedence order, and exact borders
# ---------------------------------------------------------------------------


def test_criterion_2_byma_market_open_has_highest_precedence() -> None:
    # Tuesday 14:00 ART = 17:00 UTC -> BYMA CORE; even with missing ratio/CCL/US, reason is BYMA_MARKET_OPEN
    now_open = datetime(2026, 12, 22, 14, 0, tzinfo=ART_TZ)
    res = _calc().calculate(ticker="UNKNOWN_XYZ", now=now_open)
    _assert_null_gap(res, CedearGapReason.BYMA_MARKET_OPEN)


def test_criterion_6_unconfirmed_ratio_for_unknown_or_unconfirmed_spec() -> None:
    res = _calc().calculate(
        ticker="XYZ",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=Decimal("1000"),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal("1750"),
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=Decimal("100"),
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )
    _assert_null_gap(res, CedearGapReason.UNCONFIRMED_RATIO)

    unconfirmed = CedearSpec(
        "XYZ", "XYZ", Decimal("20"), date(2026, 12, 22), "TEST", is_confirmed=False
    )
    res2 = _calc().calculate(ticker="XYZ", now=_TUE_POST_NOW_UTC, spec_override=unconfirmed)
    _assert_null_gap(res2, CedearGapReason.UNCONFIRMED_RATIO)


def test_byma_close_borders_20_min_delay_and_7_days_and_non_trading_day() -> None:
    calc = _calc()
    base = dict(
        ticker="NVDA",
        byma_close_ars=Decimal("10370.00"),
        byma_session_date=_TUE_SESSION,
        ccl_rate=Decimal("1751.30"),
        us_price_usd=Decimal("141.83"),
    )

    # Seed / non-real BYMA price -> NO_REAL_BYMA_CLOSE
    _assert_null_gap(
        calc.calculate(
            **base,
            now=_TUE_POST_NOW_UTC,
            byma_is_real=False,
            byma_observed_at=_TUE_BYMA_OBS_VALID,
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.NO_REAL_BYMA_CLOSE,
    )

    # Missing session_date (e.g., Google fallback) -> NO_REAL_BYMA_CLOSE
    _assert_null_gap(
        calc.calculate(
            ticker="NVDA",
            now=_TUE_POST_NOW_UTC,
            byma_close_ars=Decimal("10370.00"),
            byma_session_date=None,
            byma_observed_at=_TUE_BYMA_OBS_VALID,
            ccl_rate=Decimal("1751.30"),
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_price_usd=Decimal("141.83"),
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.NO_REAL_BYMA_CLOSE,
    )

    # Non-trading session_date (Saturday 2026-12-26) -> NO_REAL_BYMA_CLOSE
    _assert_null_gap(
        calc.calculate(
            ticker="NVDA",
            now=datetime(2026, 12, 26, 22, 0, tzinfo=UTC),
            byma_close_ars=Decimal("10370.00"),
            byma_session_date=date(2026, 12, 26),
            byma_observed_at=datetime(2026, 12, 26, 21, 30, tzinfo=UTC),
            ccl_rate=Decimal("1751.30"),
            ccl_observed_at=datetime(2026, 12, 26, 21, 58, tzinfo=UTC),
            us_price_usd=Decimal("141.83"),
            us_market_time=datetime(2026, 12, 26, 21, 55, tzinfo=UTC),
            us_observed_at=datetime(2026, 12, 26, 21, 59, tzinfo=UTC),
        ),
        CedearGapReason.NO_REAL_BYMA_CLOSE,
    )

    # Downloaded at 16:00 ART (before close + 20m) and never refreshed -> NO_REAL_BYMA_CLOSE
    _assert_null_gap(
        calc.calculate(
            **base,
            now=_TUE_POST_NOW_UTC,
            byma_observed_at=datetime(2026, 12, 22, 16, 0, tzinfo=ART_TZ),
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.NO_REAL_BYMA_CLOSE,
    )

    # Exact 20m border: close + 19m59s fails; close + 20m00s passes
    _assert_null_gap(
        calc.calculate(
            **base,
            now=_TUE_POST_NOW_UTC,
            byma_observed_at=_TUE_BYMA_CLOSE_UTC + timedelta(minutes=19, seconds=59),
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.NO_REAL_BYMA_CLOSE,
    )
    ok_20m = calc.calculate(
        **base,
        now=_TUE_POST_NOW_UTC,
        byma_observed_at=_TUE_BYMA_CLOSE_UTC + timedelta(minutes=20),
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )
    assert ok_20m.gap_reason is None

    # Exact 7-day border: 7d passes, 7d + 1s -> STALE_BYMA_CLOSE
    at_7d = _TUE_BYMA_CLOSE_UTC + timedelta(days=7)  # 2026-12-29 21:00 UTC (18:00 ART -> CLOSED)
    ok_7d = calc.calculate(
        **base,
        now=at_7d,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_observed_at=at_7d - timedelta(seconds=60),
        us_market_time=at_7d - timedelta(minutes=5),
        us_observed_at=at_7d - timedelta(seconds=60),
    )
    assert ok_7d.gap_reason is None

    at_7d_plus_1s = at_7d + timedelta(seconds=1)
    _assert_null_gap(
        calc.calculate(
            **base,
            now=at_7d_plus_1s,
            byma_observed_at=_TUE_BYMA_OBS_VALID,
            ccl_observed_at=at_7d_plus_1s - timedelta(seconds=60),
            us_market_time=at_7d_plus_1s - timedelta(minutes=5),
            us_observed_at=at_7d_plus_1s - timedelta(seconds=60),
        ),
        CedearGapReason.STALE_BYMA_CLOSE,
    )


def test_criterion_4_ccl_missing_and_600s_border() -> None:
    calc = _calc()
    common = dict(
        ticker="NVDA",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=Decimal("10370.00"),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal("1751.30"),
        us_price_usd=Decimal("141.83"),
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )

    _assert_null_gap(calc.calculate(**common, ccl_observed_at=None), CedearGapReason.NO_REAL_CCL)

    ok_600 = calc.calculate(**common, ccl_observed_at=_TUE_POST_NOW_UTC - timedelta(seconds=600))
    assert ok_600.gap_reason is None

    _assert_null_gap(
        calc.calculate(**common, ccl_observed_at=_TUE_POST_NOW_UTC - timedelta(seconds=601)),
        CedearGapReason.STALE_CCL,
    )


def test_criteria_3_and_5_us_price_borders_overnight_premarket_and_early_close() -> None:
    calc = _calc()
    common = dict(
        ticker="NVDA",
        byma_close_ars=Decimal("10370.00"),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal("1751.30"),
        us_price_usd=Decimal("141.83"),
    )

    # NO_US_PRICE
    _assert_null_gap(
        calc.calculate(
            ticker="NVDA",
            now=_TUE_POST_NOW_UTC,
            byma_close_ars=Decimal("10370.00"),
            byma_session_date=_TUE_SESSION,
            byma_observed_at=_TUE_BYMA_OBS_VALID,
            ccl_rate=Decimal("1751.30"),
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_price_usd=None,
            us_market_time=None,
            us_observed_at=None,
        ),
        CedearGapReason.NO_US_PRICE,
    )

    # Criterion 3: us_market_time == byma_close_at (21:00Z) -> US_PRICE_NOT_AFTER_BYMA_CLOSE
    _assert_null_gap(
        calc.calculate(
            **common,
            now=_TUE_POST_NOW_UTC,
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_BYMA_CLOSE_UTC,
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.US_PRICE_NOT_AFTER_BYMA_CLOSE,
    )

    # Criterion 5: CEDEAR last traded at 15:00 ART, US price at 16:00 ART on a 18:00 ART day -> NOT AFTER
    _assert_null_gap(
        calc.calculate(
            **common,
            now=_TUE_POST_NOW_UTC,
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=datetime(2026, 12, 22, 16, 0, tzinfo=ART_TZ),
            us_observed_at=_TUE_US_OBS_UTC,
        ),
        CedearGapReason.US_PRICE_NOT_AFTER_BYMA_CLOSE,
    )

    # Criterion 5: OVERNIGHT (22:00 ET) with POST_MARKET 19:55 ET and fresh download (60s)
    now_overnight = datetime(2026, 12, 22, 22, 0, tzinfo=ET_TZ)
    res_ov = calc.calculate(
        **common,
        now=now_overnight,
        ccl_observed_at=now_overnight - timedelta(seconds=60),
        us_market_time=datetime(2026, 12, 22, 19, 55, tzinfo=ET_TZ),
        us_observed_at=now_overnight - timedelta(seconds=60),
    )
    assert res_ov.gap_reason is None
    assert res_ov.us_price_session is SessionState.POST_MARKET
    assert res_ov.us_current_session is SessionState.OVERNIGHT
    assert res_ov.overnight_source_available is False

    # Criterion 5: PRE_MARKET with 120-min-old price (post BYMA close) downloaded 60s ago -> valid
    now_pre = datetime(2026, 12, 23, 7, 0, tzinfo=ET_TZ)  # 09:00 ART (BYMA CLOSED), US PRE_MARKET
    res_pre = calc.calculate(
        **common,
        now=now_pre,
        ccl_observed_at=now_pre - timedelta(seconds=60),
        us_market_time=now_pre - timedelta(minutes=120),  # 05:00 ET (PRE_MARKET, > Tue 18:00 ART)
        us_observed_at=now_pre - timedelta(seconds=60),
    )
    assert res_pre.gap_reason is None
    assert res_pre.us_price_session is SessionState.PRE_MARKET
    assert res_pre.us_current_session is SessionState.PRE_MARKET
    assert res_pre.overnight_source_available is True

    # Exact 600s border on us_observed_at
    assert (
        calc.calculate(
            **common,
            now=_TUE_POST_NOW_UTC,
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_POST_NOW_UTC - timedelta(seconds=600),
        ).gap_reason
        is None
    )
    _assert_null_gap(
        calc.calculate(
            **common,
            now=_TUE_POST_NOW_UTC,
            ccl_observed_at=_TUE_CCL_OBS_UTC,
            us_market_time=_TUE_US_MT_UTC,
            us_observed_at=_TUE_POST_NOW_UTC - timedelta(seconds=601),
        ),
        CedearGapReason.STALE_US_PRICE,
    )

    # Exact 96h border on us_market_time:
    # Tue 2026-12-22 post-market 19:00 ET (00:00Z Wed) + 96h = Sun 2026-12-27 00:00Z (BYMA CLOSED)
    close_24_utc = datetime(2026, 12, 24, 15, 0, tzinfo=ART_TZ).astimezone(UTC)
    us_tue_19et = datetime(2026, 12, 22, 19, 0, tzinfo=ET_TZ).astimezone(UTC)
    now_96h = us_tue_19et + timedelta(hours=96)
    assert (
        calc.calculate(
            **common,
            now=now_96h,
            ccl_observed_at=now_96h - timedelta(seconds=60),
            us_market_time=us_tue_19et,
            us_observed_at=now_96h - timedelta(seconds=60),
        ).gap_reason
        is None
    )
    now_96h_1s = now_96h + timedelta(seconds=1)
    _assert_null_gap(
        calc.calculate(
            **common,
            now=now_96h_1s,
            ccl_observed_at=now_96h_1s - timedelta(seconds=60),
            us_market_time=us_tue_19et,
            us_observed_at=now_96h_1s - timedelta(seconds=60),
        ),
        CedearGapReason.STALE_US_PRICE,
    )

    # Verify 2026-12-24 uses 15:00 ART as byma_close_at
    now_24_post = datetime(2026, 12, 24, 16, 30, tzinfo=ART_TZ)
    res_24 = calc.calculate(
        ticker="NVDA",
        now=now_24_post,
        byma_close_ars=Decimal("10370.00"),
        byma_session_date=date(2026, 12, 24),
        byma_observed_at=close_24_utc + timedelta(minutes=20),
        ccl_rate=Decimal("1751.30"),
        ccl_observed_at=now_24_post - timedelta(seconds=60),
        us_price_usd=Decimal("141.83"),
        us_market_time=close_24_utc + timedelta(minutes=30),
        us_observed_at=now_24_post - timedelta(seconds=60),
    )
    assert res_24.gap_reason is None
    assert res_24.byma_close_at == close_24_utc


def test_criterion_6_ratio_suspect_symmetric_exact_bounds_and_bounded_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calc = CedearOvernightGapCalculator(max_warning_cache=2)
    base = dict(
        now=_TUE_POST_NOW_UTC,
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )

    # SPY with wrong ratio 20 (+198.98%) -> RATIO_SUSPECT + 1 WARNING
    wrong_20 = CedearSpec("SPY", "SPY", Decimal("20"), date(2026, 12, 22), "TEST", True)
    with caplog.at_level(logging.WARNING, logger="investai.cedear_gap"):
        r1 = calc.calculate(
            ticker="SPY",
            byma_close_ars=Decimal("21680.00"),
            ccl_rate=Decimal("1751.30"),
            us_price_usd=Decimal("740.23"),
            spec_override=wrong_20,
            **base,
        )
        # Repeat same (ticker, session_date): must NOT emit a second WARNING
        r2 = calc.calculate(
            ticker="SPY",
            byma_close_ars=Decimal("21680.00"),
            ccl_rate=Decimal("1751.30"),
            us_price_usd=Decimal("740.23"),
            spec_override=wrong_20,
            **base,
        )
    _assert_null_gap(r1, CedearGapReason.RATIO_SUSPECT)
    _assert_null_gap(r2, CedearGapReason.RATIO_SUSPECT)
    suspect_logs = [rec for rec in caplog.records if "cedear_gap_ratio_suspect" in rec.getMessage()]
    assert len(suspect_logs) == 1

    # SPY with wrong ratio 120 (-50.17%) -> RATIO_SUSPECT
    wrong_120 = CedearSpec("SPY", "SPY", Decimal("120"), date(2026, 12, 22), "TEST", True)
    r_low = calc.calculate(
        ticker="SPY",
        byma_close_ars=Decimal("21680.00"),
        ccl_rate=Decimal("1751.30"),
        us_price_usd=Decimal("740.23"),
        spec_override=wrong_120,
        **base,
    )
    _assert_null_gap(r_low, CedearGapReason.RATIO_SUSPECT)

    # Exact 1.45 upper bound -> SHOWN; 1.45000001 -> RATIO_SUSPECT
    unit_spec = CedearSpec("T", "T", Decimal("1"), date(2026, 12, 22), "TEST", True)
    res_upper_exact = calc.calculate(
        ticker="T",
        byma_close_ars=Decimal("100.00"),
        ccl_rate=Decimal("1.00"),
        us_price_usd=Decimal("145.00"),
        spec_override=unit_spec,
        **base,
    )
    assert res_upper_exact.gap_reason is None
    assert res_upper_exact.gap_pct == Decimal("45.00")

    res_upper_over = calc.calculate(
        ticker="T",
        byma_close_ars=Decimal("100.00"),
        ccl_rate=Decimal("1.00"),
        us_price_usd=Decimal("145.00000001"),
        spec_override=unit_spec,
        **base,
    )
    _assert_null_gap(res_upper_over, CedearGapReason.RATIO_SUSPECT)

    # Exact 1/1.45 lower bound without division: us=100, ccl=100, ratio=145, byma=100 -> T/B = 100/145 = 1/1.45
    ratio_145 = CedearSpec("T", "T", Decimal("145"), date(2026, 12, 22), "TEST", True)
    res_lower_exact = calc.calculate(
        ticker="T",
        byma_close_ars=Decimal("100.00"),
        ccl_rate=Decimal("100.00"),
        us_price_usd=Decimal("100.00"),
        spec_override=ratio_145,
        **base,
    )
    assert res_lower_exact.gap_reason is None

    res_lower_under = calc.calculate(
        ticker="T",
        byma_close_ars=Decimal("100.00"),
        ccl_rate=Decimal("100.00"),
        us_price_usd=Decimal("99.99999999"),
        spec_override=ratio_145,
        **base,
    )
    _assert_null_gap(res_lower_under, CedearGapReason.RATIO_SUSPECT)

    # Bounded warning cache never exceeds max_warning_cache (2)
    for t_idx in ("T1", "T2", "T3", "T4"):
        sp = CedearSpec(t_idx, t_idx, Decimal("1"), date(2026, 12, 22), "TEST", True)
        calc.calculate(
            ticker=t_idx,
            byma_close_ars=Decimal("100"),
            ccl_rate=Decimal("1"),
            us_price_usd=Decimal("200"),
            spec_override=sp,
            **base,
        )
    assert len(calc._warned_suspect_keys) <= 2


@pytest.mark.parametrize(
    "bad_arg",
    ["now", "byma_observed_at", "ccl_observed_at", "us_market_time", "us_observed_at"],
)
def test_naive_datetime_rejected_explicitly(bad_arg: str) -> None:
    kwargs: dict[str, Any] = dict(
        ticker="NVDA",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=Decimal("10370.00"),
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=Decimal("1751.30"),
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=Decimal("141.83"),
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )
    kwargs[bad_arg] = datetime(2026, 12, 22, 22, 0)  # naive
    with pytest.raises(ValueError, match="timezone-aware"):
        _calc().calculate(**kwargs)


# ---------------------------------------------------------------------------
# Property-based tests (Hypothesis): sign, monotonicity, extreme inputs
# ---------------------------------------------------------------------------


_SAFE_PRICE = st.decimals(
    min_value=Decimal("10.00"),
    max_value=Decimal("10000.00"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
_SAFE_CCL = st.decimals(
    min_value=Decimal("100.00"),
    max_value=Decimal("5000.00"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
_SAFE_RATIO = st.sampled_from([spec.ratio for spec in CEDEAR_SPECS.values()])
_SAFE_FACTOR = st.decimals(
    min_value=Decimal("0.70"),
    max_value=Decimal("1.44"),
    places=4,
    allow_nan=False,
    allow_infinity=False,
)


@given(us_price=_SAFE_PRICE, ccl=_SAFE_CCL, ratio=_SAFE_RATIO, factor=_SAFE_FACTOR)
@settings(max_examples=100, deadline=None)
def test_property_sign_invariant_and_rounding_bounds(
    us_price: Decimal, ccl: Decimal, ratio: Decimal, factor: Decimal
) -> None:
    exact_theo = (us_price * ccl) / ratio
    byma_close = (exact_theo / factor).quantize(Decimal("0.01"))
    if byma_close <= Decimal("0"):
        return

    spec = CedearSpec("PROP", "PROP", ratio, date(2026, 12, 22), "TEST", True)
    res = _calc().calculate(
        ticker="PROP",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=byma_close,
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=ccl,
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=us_price,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
        spec_override=spec,
    )
    if res.gap_reason is CedearGapReason.RATIO_SUSPECT:
        return
    assert res.gap_reason is None
    assert res.theoretical_price_ars is not None
    assert res.gap_pct is not None
    if exact_theo > byma_close:
        assert res.gap_pct >= Decimal("0")
    elif exact_theo < byma_close:
        assert res.gap_pct <= Decimal("0")
    else:
        assert res.gap_pct == Decimal("0.00")


@given(
    us_price=_SAFE_PRICE,
    delta_us=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("50.00"), places=2),
    ccl=_SAFE_CCL,
    delta_ccl=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("50.00"), places=2),
    ratio=_SAFE_RATIO,
)
@settings(max_examples=80, deadline=None)
def test_property_monotonicity_in_us_price_and_ccl(
    us_price: Decimal,
    delta_us: Decimal,
    ccl: Decimal,
    delta_ccl: Decimal,
    ratio: Decimal,
) -> None:
    byma_close = ((us_price * ccl) / ratio).quantize(Decimal("0.01"))
    if byma_close <= Decimal("0"):
        return
    spec = CedearSpec("MONO", "MONO", ratio, date(2026, 12, 22), "TEST", True)
    calc = _calc()
    common = dict(
        ticker="MONO",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=byma_close,
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
        spec_override=spec,
    )

    r_base = calc.calculate(ccl_rate=ccl, us_price_usd=us_price, **common)
    r_hi_us = calc.calculate(ccl_rate=ccl, us_price_usd=us_price + delta_us, **common)
    r_hi_ccl = calc.calculate(ccl_rate=ccl + delta_ccl, us_price_usd=us_price, **common)

    assert r_base.gap_reason is None
    if r_hi_us.gap_reason is None:
        assert r_hi_us.theoretical_price_ars >= r_base.theoretical_price_ars
        assert r_hi_us.gap_pct >= r_base.gap_pct
    if r_hi_ccl.gap_reason is None:
        assert r_hi_ccl.theoretical_price_ars >= r_base.theoretical_price_ars
        assert r_hi_ccl.gap_pct >= r_base.gap_pct


_EXTREME_VALUE = st.one_of(
    st.none(),
    st.just(Decimal("0")),
    st.just(Decimal("-1")),
    st.just(Decimal("-0.0001")),
    st.just(Decimal("NaN")),
    st.just(Decimal("Infinity")),
    st.just(Decimal("-Infinity")),
    st.just(float("nan")),
    st.just(float("inf")),
    st.just("not-a-number"),
    st.decimals(allow_nan=True, allow_infinity=True),
)


@given(byma=_EXTREME_VALUE, ccl=_EXTREME_VALUE, us=_EXTREME_VALUE)
@settings(max_examples=120, deadline=None)
def test_property_extreme_inputs_never_raise(byma: Any, ccl: Any, us: Any) -> None:
    res = _calc().calculate(
        ticker="NVDA",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=byma,
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=ccl,
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=us,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )
    assert isinstance(res, CedearOvernightGapResult)
    if res.gap_reason is not None:
        assert res.theoretical_price_ars is None
        assert res.gap_nominal_ars is None
        assert res.gap_pct is None
    else:
        assert res.theoretical_price_ars is not None
        assert res.gap_nominal_ars is not None
        assert res.gap_pct is not None


def _calculate_nvda(byma: Any, ccl: Any, us: Any) -> CedearOvernightGapResult:
    return _calc().calculate(
        ticker="NVDA",
        now=_TUE_POST_NOW_UTC,
        byma_close_ars=byma,
        byma_session_date=_TUE_SESSION,
        byma_observed_at=_TUE_BYMA_OBS_VALID,
        ccl_rate=ccl,
        ccl_observed_at=_TUE_CCL_OBS_UTC,
        us_price_usd=us,
        us_market_time=_TUE_US_MT_UTC,
        us_observed_at=_TUE_US_OBS_UTC,
    )


@pytest.mark.parametrize(
    ("byma", "ccl", "us", "expected_reason"),
    [
        # Mutually consistent huge values pass the ratio check and used to break quantize().
        ("1e30", "24", "1e30", CedearGapReason.NO_REAL_BYMA_CLOSE),
        ("100", "1e30", "100", CedearGapReason.NO_REAL_CCL),
        # Used to raise decimal.Overflow in the ratio check.
        ("100", "24", "1e999999", CedearGapReason.NO_US_PRICE),
        ("100", "24", "1e-999999", CedearGapReason.NO_US_PRICE),
    ],
)
def test_implausible_magnitudes_are_treated_as_missing(
    byma: str, ccl: str, us: str, expected_reason: CedearGapReason
) -> None:
    _assert_null_gap(_calculate_nvda(byma, ccl, us), expected_reason)


def test_largest_accepted_magnitudes_do_not_raise() -> None:
    res = _calculate_nvda("999999999999", "24", "999999999999")
    assert res.gap_reason is None
    assert res.gap_pct == Decimal("0.00")


def test_tiny_negative_gap_rounds_to_unsigned_zero() -> None:
    """A gap of -0.0001% must be rendered as 0.00, never as -0.00."""
    res = _calculate_nvda("100.0001", "24", "100")
    assert res.gap_reason is None
    assert str(res.gap_pct) == "0.00"
    assert str(res.gap_nominal_ars) == "0.00"
