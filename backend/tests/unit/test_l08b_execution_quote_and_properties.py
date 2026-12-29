"""
Unit and property-based (Hypothesis) tests for L-08b T-08b.2:
- PublicMarket10YProvider.resolve_execution_quote(ticker)
- market_time ingestion (_ratchet_seed_price for Yahoo and Google Finance)
- Session open & price_in_session (including holidays, pre/post open, 24x7)
- codec.py round-trip and backwards compatibility for market_time
- sync_shared_state_if_stale()
- ToleranceBandRebalancer per-currency liquidity with fees, is_executable, price_freshness
- Hypothesis properties (Criterion 5):
  * MARKET settlement invariance w.r.t. arbitrary client_price in (0.01, 10^9)
  * LIMIT execution boundary invariant (no execution if BUY & real > limit or SELL & real < limit)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.domain.models.asset import Asset, AssetType, Sector
from app.domain.models.fx import Currency
from app.domain.models.portfolio import Holding, InvestorProfile, Portfolio
from app.domain.ports.market_state_store import MarketSnapshot
from app.domain.rules.rebalancing import TargetAllocation, ToleranceBandRebalancer
from app.domain.services.data_freshness import DataFreshness, FreshnessPolicy
from app.domain.services.market_data_provider import (
    BYMA_CURATED_UNIVERSE_MAP,
    PublicMarket10YProvider,
)
from app.domain.services.order_settlement import (
    LimitNotReachedError,
    resolve_execution_fill_price,
    settle_order,
)
from app.domain.services.portfolio_valuation import RealQuote
from app.domain.services.session_manager import ART_TZ
from app.infrastructure.cache import codec
from hypothesis import given, settings
from hypothesis import strategies as st

pytestmark = pytest.mark.unit


# Business day in BYMA: Tuesday 2026-12-22
OPEN_SESSION_ART = datetime(2026, 12, 22, 14, 0, 0, tzinfo=ART_TZ)
OPEN_JUST_AFTER_ART = datetime(2026, 12, 22, 10, 31, 0, tzinfo=ART_TZ)
CLOSED_EVENING_ART = datetime(2026, 12, 22, 22, 0, 0, tzinfo=ART_TZ)
HOLIDAY_NOON_ART = datetime(2026, 12, 25, 12, 0, 0, tzinfo=ART_TZ)  # Christmas (BYMA holiday)


@pytest.fixture(autouse=True)
def _isolate_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_LIVE_STATE", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_SESSION_OPEN", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_LAST_REAL_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_STATE_STORE", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_COORDINATOR", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_L1_REFRESHED_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "_L1_GENERATED_AT", None)
    monkeypatch.setattr(PublicMarket10YProvider, "FRESHNESS_POLICY", FreshnessPolicy())
    monkeypatch.setattr(
        PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: OPEN_SESSION_ART.astimezone(UTC))
    )


# ---------------------------------------------------------------------------
# 1. resolve_execution_quote & market_time rules
# ---------------------------------------------------------------------------


def test_resolve_execution_quote_reads_only_real_prices_with_decimal_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = OPEN_SESSION_ART.astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_utc))
    # Seed _LIVE_STATE only (no _REAL_PRICES): must NEVER be treated as a real price
    PublicMarket10YProvider._LIVE_STATE["AL30"] = {
        "ticker": "AL30",
        "last_price": 83870.0,
        "base_price": 83870.0,
    }
    missing = PublicMarket10YProvider.resolve_execution_quote("AL30")
    assert missing.has_real_price is False
    assert missing.price is None
    assert missing.is_executable is False

    # Seed _REAL_PRICES with float value susceptible to binary drift (e.g., 1234.57)
    PublicMarket10YProvider._REAL_PRICES["GGAL"] = {
        "price": 1234.57,
        "previous_close": 1200.0,
        "source": "YAHOO_LIVE",
        "observed_at": (now_utc - timedelta(seconds=30)).isoformat(),
        "market_time": (now_utc - timedelta(seconds=45)).isoformat(),
    }
    quote = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert quote.has_real_price is True
    assert quote.price == Decimal("1234.57000000")
    assert quote.freshness == DataFreshness.LIVE
    assert quote.market_open is True
    assert quote.price_in_session is True
    assert quote.is_executable is True


def test_ratchet_seed_price_market_time_validation_yahoo_and_google(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = OPEN_SESSION_ART.astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_utc))
    inst = dict(BYMA_CURATED_UNIVERSE_MAP["GGAL"])

    # Valid Yahoo Unix timestamp within 60s of observed_at
    valid_ts = int((now_utc - timedelta(seconds=15)).timestamp())
    PublicMarket10YProvider._ratchet_seed_price(
        inst,
        6500.0,
        "YAHOO_LIVE",
        6400.0,
        market_time=PublicMarket10YProvider._parse_yahoo_market_time(valid_ts, now_utc),
    )
    entry = PublicMarket10YProvider._REAL_PRICES["GGAL"]
    assert entry["market_time"] == datetime.fromtimestamp(valid_ts, tz=UTC).isoformat()

    # Future timestamp > 60s ahead of observed_at -> None
    future_ts = int((now_utc + timedelta(seconds=61)).timestamp())
    assert PublicMarket10YProvider._parse_yahoo_market_time(future_ts, now_utc) is None

    # Non-positive / bool / missing / string -> None
    for bad in (None, 0, -100, True, False, "1700000000", 1700000000.5):
        assert PublicMarket10YProvider._parse_yahoo_market_time(bad, now_utc) is None

    # Google Finance fallback must overwrite with None and NEVER keep Yahoo's previous market_time
    PublicMarket10YProvider._ratchet_seed_price(
        inst, 6510.0, "GOOGLE_BCBA_LIVE", 6400.0, market_time=None
    )
    assert PublicMarket10YProvider._REAL_PRICES["GGAL"]["market_time"] is None


def test_session_open_and_price_in_session_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Closed evening (22:00 ART), fresh observed_at (120s ago)
    now_evening = CLOSED_EVENING_ART.astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_evening))
    PublicMarket10YProvider._REAL_PRICES["GGAL"] = {
        "price": 6500.0,
        "previous_close": 6400.0,
        "source": "YAHOO_LIVE",
        "observed_at": (now_evening - timedelta(seconds=120)).isoformat(),
        "market_time": datetime(2026, 12, 22, 17, 59, tzinfo=ART_TZ).astimezone(UTC).isoformat(),
    }
    q_closed = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert q_closed.market_open is False
    assert q_closed.is_fresh is True
    assert q_closed.is_executable is False

    # 2. Holiday at 12:00 ART
    now_holiday = HOLIDAY_NOON_ART.astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_holiday))
    PublicMarket10YProvider._REAL_PRICES["GGAL"]["observed_at"] = (
        now_holiday - timedelta(seconds=30)
    ).isoformat()
    q_holiday = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert q_holiday.market_open is False

    # 3. 10:31 ART on business day, observed_at 10:30:15
    now_open = OPEN_JUST_AFTER_ART.astimezone(UTC)
    obs_open = datetime(2026, 12, 22, 10, 30, 15, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_open))

    # Previous day close 17:59 -> price_in_session False
    prev_close_mt = datetime(2026, 12, 21, 17, 59, 0, tzinfo=ART_TZ).astimezone(UTC)
    PublicMarket10YProvider._REAL_PRICES["GGAL"] = {
        "price": 6500.0,
        "previous_close": 6400.0,
        "source": "YAHOO_LIVE",
        "observed_at": obs_open.isoformat(),
        "market_time": prev_close_mt.isoformat(),
    }
    q_prev = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert q_prev.market_open is True
    assert q_prev.is_fresh is True
    assert q_prev.price_in_session is False
    assert q_prev.is_executable is False

    # None (Google fallback) -> price_in_session False
    PublicMarket10YProvider._REAL_PRICES["GGAL"]["market_time"] = None
    q_none = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert q_none.market_open is True
    assert q_none.price_in_session is False

    # Current session 10:30:05 -> price_in_session True
    in_sess_mt = datetime(2026, 12, 22, 10, 30, 5, tzinfo=ART_TZ).astimezone(UTC)
    PublicMarket10YProvider._REAL_PRICES["GGAL"]["market_time"] = in_sess_mt.isoformat()
    q_ok = PublicMarket10YProvider.resolve_execution_quote("GGAL")
    assert q_ok.market_open is True
    assert q_ok.price_in_session is True
    assert q_ok.is_executable is True


def test_codec_market_time_roundtrip_and_backward_compat() -> None:
    mt_iso = "2026-12-22T13:30:05+00:00"
    snap = MarketSnapshot(
        generated_at=datetime(2026, 12, 22, 13, 31, tzinfo=UTC),
        last_external_sync_at=datetime(2026, 12, 22, 13, 30, 30, tzinfo=UTC),
        real_prices={
            "GGAL": {
                "price": 6500.0,
                "previous_close": 6400.0,
                "source": "YAHOO_LIVE",
                "observed_at": "2026-12-22T13:30:15+00:00",
                "market_time": mt_iso,
            },
            "YPFD": {
                "price": 30000.0,
                "previous_close": 29500.0,
                "source": "GOOGLE_BCBA_LIVE",
                "observed_at": "2026-12-22T13:30:15+00:00",
                "market_time": None,
            },
        },
        quotes={},
        session_open={},
        fx=(1750.0, 1700.0),
        fx_last_update_at=datetime(2026, 12, 22, 13, 30, tzinfo=UTC),
        last_real_update_at=datetime(2026, 12, 22, 13, 30, 15, tzinfo=UTC),
    )

    encoded = codec.encode_snapshot(snap)
    decoded = codec.decode_snapshot(encoded)
    assert decoded is not None
    assert decoded.real_prices["GGAL"]["market_time"] == mt_iso
    assert decoded.real_prices["YPFD"]["market_time"] is None

    # Older v1 snapshot without market_time key decodes cleanly and resolves market_time=None
    envelope = json.loads(encoded)
    assert envelope["v"] == 1
    del envelope["data"]["real_prices"]["GGAL"]["market_time"]
    decoded_legacy = codec.decode_snapshot(json.dumps(envelope))
    assert decoded_legacy is not None
    assert decoded_legacy.real_prices["GGAL"].get("market_time") is None
    PublicMarket10YProvider._apply_snapshot(decoded_legacy)
    assert PublicMarket10YProvider.resolve_execution_quote("GGAL").market_time is None

    # Naive market_time is rejected as a cache miss
    envelope["data"]["real_prices"]["GGAL"]["market_time"] = "2026-12-22T10:30:05"
    assert codec.decode_snapshot(json.dumps(envelope)) is None


@pytest.mark.asyncio
async def test_sync_shared_state_if_stale_pulls_from_shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = OPEN_SESSION_ART.astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: now_utc))
    snap = MarketSnapshot(
        generated_at=now_utc,
        last_external_sync_at=now_utc,
        real_prices={
            "GGAL": {
                "price": 6555.0,
                "previous_close": 6400.0,
                "source": "YAHOO_LIVE",
                "observed_at": now_utc.isoformat(),
                "market_time": now_utc.isoformat(),
            }
        },
        quotes={},
        session_open={},
        fx=(1750.0, 1700.0),
        fx_last_update_at=now_utc,
        last_real_update_at=now_utc,
    )

    class _FakeSharedStore:
        shared = True
        calls = 0

        async def load_snapshot(self) -> MarketSnapshot | None:
            self.calls += 1
            return snap

        async def is_bars_failed(self, ticker: str, timeframe: str) -> bool:
            return False

        async def mark_bars_failed(self, ticker: str, timeframe: str, ttl_seconds: float) -> None:
            return None

    # No-op without shared store
    await PublicMarket10YProvider.sync_shared_state_if_stale()
    assert "GGAL" not in PublicMarket10YProvider._REAL_PRICES

    store = _FakeSharedStore()
    PublicMarket10YProvider.configure_shared_state(store, None)  # type: ignore[arg-type]
    await PublicMarket10YProvider.sync_shared_state_if_stale()
    assert store.calls == 1
    assert PublicMarket10YProvider._REAL_PRICES["GGAL"]["price"] == 6555.0


# ---------------------------------------------------------------------------
# 2. ToleranceBandRebalancer per-currency liquidity & executability
# ---------------------------------------------------------------------------


def test_rebalancer_checks_liquidity_per_currency_with_fees() -> None:
    ggal = Asset(
        ticker="GGAL",
        name="Galicia",
        asset_type=AssetType.EQUITY,
        currency=Currency.ARS,
        sector=Sector.FINANCIAL_SERVICES,
        price_unit=1,
    )
    al30d = Asset(
        ticker="AL30D",
        name="Bonar 2030 USD",
        asset_type=AssetType.BOND_SOVEREIGN,
        currency=Currency.USD,
        sector=Sector.GOVERNMENT,
        price_unit=100,
    )
    # Huge ARS cash (1,000,000 ARS) but 0 USD cash: buying AL30D (USD) must fail USD liquidity!
    portfolio = Portfolio(
        id="pf-liq",
        name="Bimonetary Liquidity",
        investor_profile=InvestorProfile.MODERATE,
        cash_balance_ars=Decimal("1000000.00"),
        cash_balance_usd=Decimal("0.00"),
        holdings=[
            Holding(ggal, Decimal("100"), Decimal("6000"), Decimal("6000"), Currency.ARS),
            Holding(al30d, Decimal("100"), Decimal("68.00"), Decimal("68.00"), Currency.USD),
        ],
    )
    targets = [
        TargetAllocation(
            ticker="GGAL", target_weight=Decimal("30.00"), tolerance_band=Decimal("1.00")
        ),
        TargetAllocation(
            ticker="AL30D", target_weight=Decimal("50.00"), tolerance_band=Decimal("1.00")
        ),
    ]
    real_quotes = {
        "GGAL": RealQuote(price=Decimal("6000.00"), freshness="LIVE"),
        "AL30D": RealQuote(price=Decimal("68.00"), freshness="LIVE"),
    }
    plan = ToleranceBandRebalancer.generate_plan(
        portfolio=portfolio,
        targets=targets,
        fx_ccl=Decimal("1750.00"),
        real_quotes=real_quotes,
    )
    assert plan.is_liquidity_sufficient is False
    assert plan.liquidity_warning is not None
    assert "USD" in plan.liquidity_warning


# ---------------------------------------------------------------------------
# 3. Criterion 5 — Hypothesis Property-Based Tests
# ---------------------------------------------------------------------------


@settings(max_examples=80, deadline=None)
@given(
    client_price=st.decimals(
        min_value=Decimal("0.01"),
        max_value=Decimal("999999999.99"),
        places=2,
        allow_nan=False,
        allow_infinity=False,
    ),
    side=st.sampled_from(["BUY", "SELL"]),
    quantity=st.integers(min_value=1, max_value=500),
    price_unit=st.sampled_from([1, 100]),
)
def test_hypothesis_market_accounting_invariant_to_client_price(
    client_price: Decimal,
    side: str,
    quantity: int,
    price_unit: int,
) -> None:
    """
    Criterion 5a: For any arbitrary client_price in (0.01, 10^9) and fixed LIVE real_price,
    the accounting outcome of a MARKET order is strictly invariant with respect to client_price.
    """
    real_price = Decimal("6500.00000000") if price_unit == 1 else Decimal("83870.00000000")
    cash = Decimal("50000000.00")
    held_qty = Decimal("1000")
    held_avg = Decimal("6000.00") if price_unit == 1 else Decimal("80000.00")

    fill_with_client = resolve_execution_fill_price(
        order_type="MARKET",
        side=side,
        real_price=real_price,
        limit_price=None,
        client_price=client_price,
    )
    fill_without_client = resolve_execution_fill_price(
        order_type="MARKET",
        side=side,
        real_price=real_price,
        limit_price=None,
        client_price=None,
    )

    assert fill_with_client == real_price
    assert fill_with_client == fill_without_client

    res_with_client = settle_order(
        side=side,
        quantity=quantity,
        price=fill_with_client,
        cash=cash,
        held_quantity=held_qty,
        held_average_price=held_avg,
        price_unit=price_unit,
    )
    res_baseline = settle_order(
        side=side,
        quantity=quantity,
        price=real_price,
        cash=cash,
        held_quantity=held_qty,
        held_average_price=held_avg,
        price_unit=price_unit,
    )
    assert res_with_client == res_baseline


@settings(max_examples=120, deadline=None)
@given(
    side=st.sampled_from(["BUY", "SELL"]),
    real_price=st.decimals(
        min_value=Decimal("0.01"),
        max_value=Decimal("1000000.00"),
        places=2,
        allow_nan=False,
        allow_infinity=False,
    ),
    limit_price=st.decimals(
        min_value=Decimal("0.01"),
        max_value=Decimal("1000000.00"),
        places=2,
        allow_nan=False,
        allow_infinity=False,
    ),
)
def test_hypothesis_limit_order_crossing_invariant(
    side: str,
    real_price: Decimal,
    limit_price: Decimal,
) -> None:
    """
    Criterion 5b: For LIMIT orders, no execution occurs when (BUY and real > limit)
    or (SELL and real < limit); when it crosses, fill price equals real_price (limit or better).
    """
    should_reject = (side == "BUY" and real_price > limit_price) or (
        side == "SELL" and real_price < limit_price
    )
    if should_reject:
        with pytest.raises(LimitNotReachedError):
            resolve_execution_fill_price(
                order_type="LIMIT",
                side=side,
                real_price=real_price,
                limit_price=limit_price,
            )
    else:
        fill = resolve_execution_fill_price(
            order_type="LIMIT",
            side=side,
            real_price=real_price,
            limit_price=limit_price,
        )
        assert fill == real_price
        if side == "BUY":
            assert fill <= limit_price
        else:
            assert fill >= limit_price


def test_rebalance_never_sells_more_than_the_held_quantity() -> None:
    """Weights are rounded to 0.01 %, so on large positions the estimate can exceed the holding."""

    def position(ticker: str, quantity: str) -> Holding:
        return Holding(
            asset=Asset(
                ticker=ticker, name=ticker, asset_type=AssetType.EQUITY, currency=Currency.ARS
            ),
            quantity=Decimal(quantity),
            average_buy_price=Decimal("1"),
            current_price=Decimal("1"),
        )

    portfolio = Portfolio(
        id="p",
        name="p",
        investor_profile=InvestorProfile.MODERATE,
        holdings=[position("GGAL", "199960"), position("YPFD", "800040")],
    )
    plan = ToleranceBandRebalancer.generate_plan(
        portfolio=portfolio,
        targets=[TargetAllocation(ticker="GGAL", target_weight=Decimal("0"))],
    )
    assert plan.orders[0].estimated_shares == 199960
