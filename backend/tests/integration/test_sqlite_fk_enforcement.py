"""
Integration test for OBS-G1-18 (c): SQLite test harness enforces PRAGMA foreign_keys=ON.

Criterion 7 of docs/designs/L-09/01-series-de-tiempo.md.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import USES_POSTGRES

pytestmark = pytest.mark.integration


async def test_sqlite_harness_enforces_foreign_keys_on_orphan_holding(
    db_session: AsyncSession,
) -> None:
    """Inserting a HoldingModel with a nonexistent asset_ticker must raise IntegrityError."""
    if not USES_POSTGRES:
        fk_enabled = (await db_session.execute(sa.text("PRAGMA foreign_keys"))).scalar_one()
        assert fk_enabled == 1

    now = datetime.now(UTC)
    user = UserModel(
        id=str(uuid.uuid4()),
        email=f"fk-test-{uuid.uuid4().hex[:8]}@investai.test",
        hashed_password="x",
        full_name="FK Test",
        is_active=True,
        role="TRADER",
        investor_profile="MODERATE",
        created_at=now,
        updated_at=now,
    )
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=user.id,
        name="FK Portfolio",
        investor_profile="MODERATE",
        cash_balance_ars=Decimal("0"),
        cash_balance_usd=Decimal("0"),
        updated_at=now,
    )
    db_session.add_all([user, portfolio])
    await db_session.flush()

    orphan = HoldingModel(
        portfolio_id=portfolio.id,
        asset_ticker="NO_EXISTE",
        quantity=Decimal("10"),
        average_buy_price=Decimal("100"),
        current_price=Decimal("100"),
    )
    db_session.add(orphan)
    with pytest.raises(IntegrityError):
        await db_session.flush()
