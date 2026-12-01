"""
Suite de integración del Módulo 6.3 Fase 1: servicio de reconciliación de portafolios,
consolidación de lotes duplicados, sincronización snapshot vs. merge y anti-IDOR.
Corre sobre el harness compartido de ``tests/conftest.py`` (PostgreSQL con
``TEST_DATABASE_URL``; si no, SQLite en memoria, ADR-0007).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

import app.models  # noqa: F401 - register ORM metadata
import pytest
from app.domain.services.ingestion.data_cleaning_pipeline import (
    CleanHoldingRecord,
    CleaningErrorCode,
    InvalidHoldingRecord,
)
from app.domain.services.portfolio_reconciliation import (
    EmptyReconciliationSnapshotError,
    HoldingReconciliationEvent,
    PortfolioReconciliationPlanner,
    ReconciliationAction,
    ReconciliationMode,
    ReconciliationPortfolioNotFoundError,
    ReconciliationReport,
)
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.ingestion import IngestionReportSummary
from app.services.portfolio_reconciliation_service import PortfolioReconciliationService
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class ReconciliationSeed:
    """Identificadores de los datos sembrados para cada prueba."""

    owner_id: str
    other_user_id: str
    portfolio_id: str


@pytest.fixture
def service() -> PortfolioReconciliationService:
    return PortfolioReconciliationService()


@pytest.fixture
def planner() -> PortfolioReconciliationPlanner:
    return PortfolioReconciliationPlanner()


@pytest.fixture
async def seed(db_session: AsyncSession) -> ReconciliationSeed:
    """Siembra dueño, segundo usuario (anti-IDOR), cartera, activos y tenencias iniciales."""
    seed = ReconciliationSeed(
        owner_id=str(uuid.uuid4()),
        other_user_id=str(uuid.uuid4()),
        portfolio_id=str(uuid.uuid4()),
    )
    owner = UserModel(
        id=seed.owner_id,
        email="owner@investai.com",
        hashed_password="hashed_password_1",
    )
    other = UserModel(
        id=seed.other_user_id,
        email="other@investai.com",
        hashed_password="hashed_password_2",
    )
    portfolio = PortfolioModel(
        id=seed.portfolio_id,
        user_id=seed.owner_id,
        name="Cartera Principal ALyC",
        cash_balance_ars=Decimal("100000"),
        cash_balance_usd=Decimal("500"),
    )
    db_session.add_all([owner, other, portfolio])

    # Seed initial assets and holdings: GGAL (100 @ 1500), YPFD (50 @ 20000), COME (500 @ 120)
    assets = [
        AssetModel(
            ticker="GGAL",
            name="Grupo Financiero Galicia",
            asset_type="EQUITY",
            currency="ARS",
            sector="FINANCIALS",
            market="BYMA",
        ),
        AssetModel(
            ticker="YPFD",
            name="YPF S.A.",
            asset_type="EQUITY",
            currency="ARS",
            sector="ENERGY",
            market="BYMA",
        ),
        AssetModel(
            ticker="COME",
            name="Sociedad Comercial del Plata",
            asset_type="EQUITY",
            currency="ARS",
            sector="CONGLOMERATE",
            market="BYMA",
        ),
    ]
    holdings = [
        HoldingModel(
            portfolio_id=seed.portfolio_id,
            asset_ticker="GGAL",
            quantity=Decimal("100"),
            average_buy_price=Decimal("1500"),
            current_price=Decimal("1550"),
        ),
        HoldingModel(
            portfolio_id=seed.portfolio_id,
            asset_ticker="YPFD",
            quantity=Decimal("50"),
            average_buy_price=Decimal("20000"),
            current_price=Decimal("21000"),
        ),
        HoldingModel(
            portfolio_id=seed.portfolio_id,
            asset_ticker="COME",
            quantity=Decimal("500"),
            average_buy_price=Decimal("120"),
            current_price=Decimal("125"),
        ),
    ]
    db_session.add_all(assets + holdings)
    await db_session.commit()
    return seed


def test_consolidate_clean_records_single_and_duplicate_lots_weighted_avg_price(
    planner: PortfolioReconciliationPlanner,
) -> None:
    """
    Verify duplicate lots of the same ticker (e.g. free balance + pledged/caucion)
    are consolidated with summed quantity and exact quantity-weighted average
    purchase price, preserving first-appearance order.
    """
    records = [
        CleanHoldingRecord(
            row_number=2,
            ticker="GGAL",
            quantity=Decimal("100"),
            avg_price=Decimal("1500.00"),
            currency="ARS",
        ),
        CleanHoldingRecord(
            row_number=3,
            ticker="AAPL",
            quantity=Decimal("10"),
            avg_price=Decimal("24000.12345"),
            currency="ARS",
        ),
        CleanHoldingRecord(
            row_number=4,
            ticker="GGAL",
            quantity=Decimal("300"),
            avg_price=Decimal("1700.00"),
            currency="ARS",
        ),
    ]

    consolidated, warnings = planner.consolidate_clean_records(records)
    assert len(consolidated) == 2
    assert [r.ticker for r in consolidated] == ["GGAL", "AAPL"]

    # GGAL: total_qty = 400, weighted_avg_price = (100*1500 + 300*1700) / 400 = 1650.0000
    ggal = consolidated[0]
    assert ggal.quantity == Decimal("400.0000")
    assert ggal.avg_price == Decimal("1650.0000")
    assert ggal.currency == "ARS"

    # AAPL: single lot quantized to 8 decimals (1e-8)
    aapl = consolidated[1]
    assert aapl.quantity == Decimal("10.00000000")
    assert aapl.avg_price == Decimal("24000.12345000")
    assert len(warnings) == 1
    assert "Consolidated 2 lots for ticker 'GGAL'" in warnings[0]


def test_consolidate_clean_records_cross_currency_and_partial_price_warnings(
    planner: PortfolioReconciliationPlanner,
) -> None:
    """
    Verify cross-currency duplicate lots emit an explicit warning and never
    average ARS with USD prices, and partial missing prices compute weighted
    average strictly over priced lots.
    """
    records = [
        CleanHoldingRecord(
            row_number=2,
            ticker="AL30",
            quantity=Decimal("1000"),
            avg_price=Decimal("700.00"),
            currency="ARS",
        ),
        CleanHoldingRecord(
            row_number=3,
            ticker="AL30",
            quantity=Decimal("500"),
            avg_price=Decimal("0.55"),
            currency="USD",
        ),
        CleanHoldingRecord(
            row_number=4,
            ticker="PAMP",
            quantity=Decimal("200"),
            avg_price=Decimal("2500.00"),
            currency="ARS",
        ),
        CleanHoldingRecord(
            row_number=5,
            ticker="PAMP",
            quantity=Decimal("100"),
            avg_price=None,
            currency="ARS",
        ),
    ]

    consolidated, warnings = planner.consolidate_clean_records(records)
    assert len(consolidated) == 2

    al30 = consolidated[0]
    assert al30.quantity == Decimal("1500.0000")
    assert al30.currency == "ARS"
    # USD lot price (0.55) must not pollute ARS average price (700.0000)
    assert al30.avg_price == Decimal("700.0000")

    pamp = consolidated[1]
    assert pamp.quantity == Decimal("300.0000")
    assert pamp.avg_price == Decimal("2500.0000")

    assert any("Cross-currency lots detected for ticker 'AL30'" in w for w in warnings)
    assert any(
        "Partial average purchase price across lots for ticker 'PAMP'" in w for w in warnings
    )


async def test_reconcile_portfolio_snapshot_lifecycle_added_updated_unchanged_removed(
    service: PortfolioReconciliationService, db_session: AsyncSession, seed: ReconciliationSeed
) -> None:
    """
    Verify SNAPSHOT reconciliation adds new holdings, updates modified holdings,
    marks identical holdings as UNCHANGED, and removes holdings absent from
    the incoming statement without orphan or FK constraint errors.
    """
    incoming = [
        # GGAL: quantity increased from 100 -> 150, avg_price 1500 -> 1600 (UPDATED)
        CleanHoldingRecord(
            row_number=2,
            ticker="GGAL",
            quantity=Decimal("150"),
            avg_price=Decimal("1600"),
            currency="ARS",
        ),
        # YPFD: identical 50 @ 20000 (UNCHANGED)
        CleanHoldingRecord(
            row_number=3,
            ticker="YPFD",
            quantity=Decimal("50"),
            avg_price=Decimal("20000"),
            currency="ARS",
        ),
        # AAPL: brand new position 10 @ 24000 (ADDED)
        CleanHoldingRecord(
            row_number=4,
            ticker="AAPL",
            quantity=Decimal("10"),
            avg_price=Decimal("24000"),
            currency="ARS",
        ),
        # COME is omitted -> must be REMOVED in SNAPSHOT mode
    ]

    report = await service.reconcile_portfolio(
        db=db_session,
        portfolio_id=seed.portfolio_id,
        clean_records=incoming,
        mode=ReconciliationMode.SNAPSHOT,
        user_id=seed.owner_id,
    )
    await db_session.commit()

    assert report.portfolio_id == seed.portfolio_id
    assert report.mode == ReconciliationMode.SNAPSHOT
    assert report.added_count == 1
    assert report.updated_count == 1
    assert report.unchanged_count == 1
    assert report.removed_count == 1
    assert report.total_holdings_after == 3

    events_by_ticker = {e.ticker: e for e in report.events}
    assert events_by_ticker["GGAL"].action == ReconciliationAction.UPDATED
    assert events_by_ticker["GGAL"].quantity_delta == Decimal("50.0000")
    assert events_by_ticker["YPFD"].action == ReconciliationAction.UNCHANGED
    assert events_by_ticker["YPFD"].quantity_delta == Decimal("0.0000")
    assert events_by_ticker["AAPL"].action == ReconciliationAction.ADDED
    assert events_by_ticker["AAPL"].quantity_delta == Decimal("10.0000")
    assert events_by_ticker["COME"].action == ReconciliationAction.REMOVED
    assert events_by_ticker["COME"].previous_quantity == Decimal("500.0000")
    assert events_by_ticker["COME"].new_quantity == Decimal("0.0000")
    assert events_by_ticker["COME"].quantity_delta == Decimal("-500.0000")

    # Verify persisted DB state
    stmt = select(HoldingModel).where(HoldingModel.portfolio_id == seed.portfolio_id)
    persisted = (await db_session.execute(stmt)).scalars().all()
    persisted_tickers = {h.asset_ticker: h for h in persisted}
    assert set(persisted_tickers.keys()) == {"GGAL", "YPFD", "AAPL"}
    assert persisted_tickers["GGAL"].quantity == 150.0
    assert persisted_tickers["GGAL"].average_buy_price == 1600.0
    assert persisted_tickers["AAPL"].quantity == 10.0


async def test_reconcile_portfolio_merge_mode_preserves_unmentioned_holdings(
    service: PortfolioReconciliationService, db_session: AsyncSession, seed: ReconciliationSeed
) -> None:
    """
    Verify MERGE mode upserts incoming holdings without deleting existing
    portfolio positions absent from the statement, and preserves historical
    average purchase price when an incoming update has avg_price=None.
    """
    incoming = [
        # GGAL updated quantity with missing avg_price -> preserves 1500.0000
        CleanHoldingRecord(
            row_number=2,
            ticker="GGAL",
            quantity=Decimal("125"),
            avg_price=None,
            currency="ARS",
        ),
        # NVDA added without avg_price -> stored as 0.0 in ORM, None in event
        CleanHoldingRecord(
            row_number=3,
            ticker="NVDA",
            quantity=Decimal("20"),
            avg_price=None,
            currency="USD",
        ),
    ]

    report = await service.reconcile_portfolio(
        db=db_session,
        portfolio_id=seed.portfolio_id,
        clean_records=incoming,
        mode=ReconciliationMode.MERGE,
        user_id=seed.owner_id,
    )
    await db_session.commit()

    assert report.mode == ReconciliationMode.MERGE
    assert report.added_count == 1
    assert report.updated_count == 1
    assert report.removed_count == 0
    assert report.unchanged_count == 0
    # 3 initial (GGAL, YPFD, COME) + 1 added (NVDA) = 4 total holdings after
    assert report.total_holdings_after == 4

    events_by_ticker = {e.ticker: e for e in report.events}
    assert events_by_ticker["GGAL"].new_avg_price == Decimal("1500.0000")
    assert events_by_ticker["NVDA"].new_avg_price is None
    assert any("preserved historical average price" in w for w in report.warnings)


async def test_reconcile_portfolio_empty_snapshot_guard_and_override(
    service: PortfolioReconciliationService, db_session: AsyncSession, seed: ReconciliationSeed
) -> None:
    """
    Verify empty SNAPSHOT is blocked by default with EmptyReconciliationSnapshotError,
    and allowed only when allow_empty_snapshot=True.
    """
    with pytest.raises(EmptyReconciliationSnapshotError):
        await service.reconcile_portfolio(
            db=db_session,
            portfolio_id=seed.portfolio_id,
            clean_records=[],
            mode=ReconciliationMode.SNAPSHOT,
            user_id=seed.owner_id,
            allow_empty_snapshot=False,
        )

    report = await service.reconcile_portfolio(
        db=db_session,
        portfolio_id=seed.portfolio_id,
        clean_records=[],
        mode=ReconciliationMode.SNAPSHOT,
        user_id=seed.owner_id,
        allow_empty_snapshot=True,
    )
    await db_session.commit()

    assert report.removed_count == 3
    assert report.total_holdings_after == 0


async def test_reconcile_portfolio_anti_idor_ownership_and_missing_portfolio(
    service: PortfolioReconciliationService, db_session: AsyncSession, seed: ReconciliationSeed
) -> None:
    """
    Verify non-existent portfolio IDs and cross-tenant access attempts raise
    ReconciliationPortfolioNotFoundError without modifying database holdings.
    """
    incoming = [
        CleanHoldingRecord(
            row_number=2,
            ticker="GGAL",
            quantity=Decimal("999"),
            avg_price=Decimal("1500"),
            currency="ARS",
        )
    ]

    # Wrong user_id (anti-IDOR/BOLA)
    with pytest.raises(ReconciliationPortfolioNotFoundError):
        await service.reconcile_portfolio(
            db=db_session,
            portfolio_id=seed.portfolio_id,
            clean_records=incoming,
            mode=ReconciliationMode.SNAPSHOT,
            user_id=seed.other_user_id,
        )

    # Non-existent portfolio_id
    with pytest.raises(ReconciliationPortfolioNotFoundError):
        await service.reconcile_portfolio(
            db=db_session,
            portfolio_id=str(uuid.uuid4()),
            clean_records=incoming,
            mode=ReconciliationMode.SNAPSHOT,
            user_id=seed.owner_id,
        )


def test_reconciliation_event_and_report_model_validators() -> None:
    """
    Verify HoldingReconciliationEvent and ReconciliationReport enforce strict
    accounting delta and action count invariants.
    """
    # Mismatched delta
    with pytest.raises(ValidationError):
        HoldingReconciliationEvent(
            ticker="GGAL",
            action=ReconciliationAction.UPDATED,
            previous_quantity=Decimal("100"),
            new_quantity=Decimal("150"),
            quantity_delta=Decimal("20"),
        )

    # ADDED with previous_quantity > 0
    with pytest.raises(ValidationError):
        HoldingReconciliationEvent(
            ticker="GGAL",
            action=ReconciliationAction.ADDED,
            previous_quantity=Decimal("10"),
            new_quantity=Decimal("50"),
            quantity_delta=Decimal("40"),
        )

    # REMOVED with new_quantity > 0
    with pytest.raises(ValidationError):
        HoldingReconciliationEvent(
            ticker="GGAL",
            action=ReconciliationAction.REMOVED,
            previous_quantity=Decimal("50"),
            new_quantity=Decimal("10"),
            quantity_delta=Decimal("-40"),
        )

    # UNCHANGED with non-zero delta
    with pytest.raises(ValidationError):
        HoldingReconciliationEvent(
            ticker="GGAL",
            action=ReconciliationAction.UNCHANGED,
            previous_quantity=Decimal("50"),
            new_quantity=Decimal("60"),
            quantity_delta=Decimal("10"),
        )

    # ReconciliationReport with mismatched event counts
    with pytest.raises(ValidationError):
        ReconciliationReport(
            portfolio_id="p-1",
            mode=ReconciliationMode.SNAPSHOT,
            events=[],
            added_count=1,
            updated_count=0,
            removed_count=0,
            unchanged_count=0,
            total_holdings_after=1,
        )


def test_ingestion_report_summary_contract_invariants() -> None:
    """
    Verify IngestionReportSummary enforces row count invariants
    (valid_records_count + invalid_records_count == total_rows_parsed and
    invalid_records_count == len(invalid_records)) and extra='forbid'.
    """
    rec_report = ReconciliationReport(
        portfolio_id="p-1",
        mode=ReconciliationMode.SNAPSHOT,
        events=[
            HoldingReconciliationEvent(
                ticker="GGAL",
                action=ReconciliationAction.ADDED,
                previous_quantity=Decimal("0.0000"),
                new_quantity=Decimal("100.0000"),
                quantity_delta=Decimal("100.0000"),
            )
        ],
        added_count=1,
        updated_count=0,
        removed_count=0,
        unchanged_count=0,
        total_holdings_after=1,
    )
    invalid_item = InvalidHoldingRecord(
        row_number=3,
        raw_ticker="BAD",
        raw_quantity="-10",
        error_code=CleaningErrorCode.NEGATIVE_QUANTITY,
        reason="Quantity must be positive",
    )

    valid_summary = IngestionReportSummary(
        filename="balanz_tenencias.csv",
        portfolio_id="p-1",
        mode=ReconciliationMode.SNAPSHOT,
        total_rows_parsed=2,
        valid_records_count=1,
        invalid_records_count=1,
        invalid_records=[invalid_item],
        reconciliation=rec_report,
        warnings=["Row 3 rejected"],
    )
    assert valid_summary.total_rows_parsed == 2
    assert valid_summary.valid_records_count == 1
    assert valid_summary.invalid_records_count == 1

    # Mismatch between valid + invalid and total_rows_parsed
    with pytest.raises(ValidationError):
        IngestionReportSummary(
            filename="balanz_tenencias.csv",
            portfolio_id="p-1",
            mode=ReconciliationMode.SNAPSHOT,
            total_rows_parsed=5,
            valid_records_count=1,
            invalid_records_count=1,
            invalid_records=[invalid_item],
            reconciliation=rec_report,
        )

    # Mismatch between invalid_records_count and len(invalid_records)
    with pytest.raises(ValidationError):
        IngestionReportSummary(
            filename="balanz_tenencias.csv",
            portfolio_id="p-1",
            mode=ReconciliationMode.SNAPSHOT,
            total_rows_parsed=2,
            valid_records_count=1,
            invalid_records_count=1,
            invalid_records=[],
            reconciliation=rec_report,
        )

    # extra="forbid" enforcement
    with pytest.raises(ValidationError):
        IngestionReportSummary(
            filename="balanz_tenencias.csv",
            portfolio_id="p-1",
            mode=ReconciliationMode.SNAPSHOT,
            total_rows_parsed=1,
            valid_records_count=1,
            invalid_records_count=0,
            invalid_records=[],
            reconciliation=rec_report,
            unexpected_field="injected",  # type: ignore[call-arg]
        )


async def test_adversarial_equivalent_suffixes_consolidate_and_raw_fields_isolated(
    service: PortfolioReconciliationService,
    planner: PortfolioReconciliationPlanner,
    db_session: AsyncSession,
    seed: ReconciliationSeed,
) -> None:
    """
    Verify rows with equivalent exchange suffixes ('AL30' and 'AL30.BA') cleaned
    via DataCleaningPipeline consolidate into a single holding without triggering
    UniqueConstraint violations, and raw_fields is shallow-copied defensively.
    """
    from app.domain.services.ingestion import DataCleaningPipeline, RawHoldingRecord

    source_fields = {"Especie": "AL30.BA", "Nota": "Original"}
    raw_rows = [
        RawHoldingRecord(
            row_number=2,
            raw_ticker="AL30",
            raw_quantity="400",
            raw_avg_price="800,00",
            raw_currency="ARS",
            raw_fields=source_fields,
        ),
        RawHoldingRecord(
            row_number=3,
            raw_ticker="AL30.BA",
            raw_quantity="600",
            raw_avg_price="900,00",
            raw_currency="ARS",
            raw_fields={"Especie": "AL30.BA"},
        ),
    ]
    clean_res = DataCleaningPipeline().clean_records(raw_rows)
    assert clean_res.total_valid == 2

    consolidated, _ = planner.consolidate_clean_records(clean_res.valid_records)
    assert len(consolidated) == 1
    clean_res.valid_records[0].raw_fields["Nota"] = "Mutated"
    assert consolidated[0].raw_fields["Nota"] == "Original"

    report = await service.reconcile_portfolio(
        db=db_session,
        portfolio_id=seed.portfolio_id,
        clean_records=clean_res.valid_records,
        mode=ReconciliationMode.MERGE,
        user_id=seed.owner_id,
    )
    await db_session.commit()
    assert report.added_count == 1
    assert report.events[0].ticker == "AL30"
    assert report.events[0].new_quantity == Decimal("1000.0000")
    assert report.events[0].new_avg_price == Decimal("860.0000")
