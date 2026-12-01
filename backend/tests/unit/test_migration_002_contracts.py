"""Contract tests tying migration 002 to the domain code it must not import (L-01)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from app.domain.services.order_settlement import USD_NATIVE_TICKERS

_MIGRATION = (
    Path(__file__).resolve().parent.parent.parent
    / "alembic"
    / "versions"
    / "002_monetary_numeric_20_8.py"
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_002_under_test", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_usd_native_tickers_match_order_settlement() -> None:
    """The migration keeps a frozen copy (it must not import app code); it must not drift."""
    migration = _load_migration()

    assert len(migration._USD_NATIVE_TICKERS) == len(set(migration._USD_NATIVE_TICKERS))
    assert frozenset(migration._USD_NATIVE_TICKERS) == USD_NATIVE_TICKERS
