"""
Unit tests for the pure half of portfolio reconciliation (Module 6.3).

The domain module must not depend on SQLAlchemy or ORM models: the planner
receives persisted holdings as snapshots and returns a plan that the
application service applies to the database.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest
from app.domain.services.ingestion.data_cleaning_pipeline import CleanHoldingRecord
from app.domain.services.portfolio_reconciliation import (
    EmptyReconciliationSnapshotError,
    PersistedHoldingSnapshot,
    PortfolioReconciliationPlanner,
    ReconciliationAction,
    ReconciliationMode,
)

pytestmark = pytest.mark.unit

DOMAIN_MODULE = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "domain"
    / "services"
    / "portfolio_reconciliation.py"
)
FORBIDDEN_IMPORT_PREFIXES = ("sqlalchemy", "app.models", "app.infrastructure", "app.services")


def _imported_modules(source: str) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _record(
    ticker: str, quantity: str, avg_price: str | None, currency: str = "ARS"
) -> CleanHoldingRecord:
    return CleanHoldingRecord(
        row_number=1,
        ticker=ticker,
        quantity=Decimal(quantity),
        avg_price=Decimal(avg_price) if avg_price is not None else None,
        currency=currency,
        raw_fields={},
    )


def _snapshot(
    ticker: str, quantity: str, avg_price: str, current_price: str = "0"
) -> PersistedHoldingSnapshot:
    return PersistedHoldingSnapshot(
        ticker=ticker,
        quantity=Decimal(quantity),
        average_buy_price=Decimal(avg_price),
        current_price=Decimal(current_price),
        has_asset=True,
        asset_currency="ARS",
    )


@pytest.fixture
def planner() -> PortfolioReconciliationPlanner:
    return PortfolioReconciliationPlanner()


def test_domain_module_does_not_import_persistence_frameworks() -> None:
    imported = _imported_modules(DOMAIN_MODULE.read_text(encoding="utf-8"))

    offending = [m for m in imported if m.startswith(FORBIDDEN_IMPORT_PREFIXES)]

    assert offending == []


def test_plan_snapshot_classifies_added_updated_unchanged_and_removed(
    planner: PortfolioReconciliationPlanner,
) -> None:
    existing = {
        "GGAL": _snapshot("GGAL", "100", "1500", "1550"),
        "YPFD": _snapshot("YPFD", "50", "20000", "21000"),
        "COME": _snapshot("COME", "500", "120", "125"),
    }
    records = [
        _record("GGAL", "150", "1600"),
        _record("YPFD", "50", "20000"),
        _record("PAMP", "10", "2500"),
    ]

    plan = planner.plan(existing, records, ReconciliationMode.SNAPSHOT)

    assert [(e.ticker, e.action) for e in plan.events] == [
        ("GGAL", ReconciliationAction.UPDATED),
        ("YPFD", ReconciliationAction.UNCHANGED),
        ("PAMP", ReconciliationAction.ADDED),
        ("COME", ReconciliationAction.REMOVED),
    ]
    assert [(u.ticker, u.quantity, u.average_buy_price) for u in plan.updates] == [
        ("GGAL", Decimal("150.00000000"), Decimal("1600.00000000"))
    ]
    assert [(a.record.ticker, a.current_price) for a in plan.additions] == [
        ("PAMP", Decimal("2500.00000000"))
    ]
    assert plan.removals == ("COME",)


def test_plan_merge_keeps_unmentioned_and_preserved_holdings(
    planner: PortfolioReconciliationPlanner,
) -> None:
    existing = {
        "GGAL": _snapshot("GGAL", "100", "1500"),
        "COME": _snapshot("COME", "500", "120"),
    }

    merge_plan = planner.plan(existing, [_record("GGAL", "100", "1500")], ReconciliationMode.MERGE)
    preserved_plan = planner.plan(
        existing,
        [_record("GGAL", "100", "1500")],
        ReconciliationMode.SNAPSHOT,
        preserve_tickers={" come "},
    )

    assert merge_plan.removals == ()
    assert preserved_plan.removals == ()


def test_ensure_snapshot_allowed_rejects_empty_snapshot_without_override(
    planner: PortfolioReconciliationPlanner,
) -> None:
    with pytest.raises(EmptyReconciliationSnapshotError):
        planner.ensure_snapshot_allowed(ReconciliationMode.SNAPSHOT, 0, allow_empty_snapshot=False)

    planner.ensure_snapshot_allowed(ReconciliationMode.SNAPSHOT, 0, allow_empty_snapshot=True)
    planner.ensure_snapshot_allowed(ReconciliationMode.MERGE, 0, allow_empty_snapshot=False)


def test_plan_keeps_stored_currency_when_report_changes_it_without_a_price(
    planner: PortfolioReconciliationPlanner,
) -> None:
    """A stored ARS cost must never be relabelled as USD (L-08c)."""
    existing = {"GGAL": _snapshot("GGAL", "100", "5000", "5500")}

    plan = planner.plan(existing, [_record("GGAL", "120", None, "USD")], ReconciliationMode.MERGE)

    update = plan.updates[0]
    assert update.quantity == Decimal("120")
    assert update.average_buy_price == Decimal("5000")
    assert update.asset_currency is None
    assert update.current_price is None
    assert plan.events[0].currency == "ARS"
