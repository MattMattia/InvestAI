"""
Integridad del esquema relacional y de las relaciones ORM (usuarios, activos, carteras,
posiciones, snapshots de auditoría y órdenes de rebalanceo).
Corre sobre el harness compartido de ``tests/conftest.py`` (PostgreSQL con
``TEST_DATABASE_URL``; si no, SQLite en memoria, ADR-0007).
"""

from decimal import Decimal

import pytest
from app.core.database import Base
from app.models import (
    AssetModel,
    HoldingModel,
    PortfolioModel,
    RebalanceOrderModel,
    RiskAuditSnapshotModel,
    UserModel,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

pytestmark = pytest.mark.integration


def test_schema_metadata_tables_registered() -> None:
    tables = Base.metadata.tables
    expected_tables = {
        "users",
        "assets",
        "portfolios",
        "holdings",
        "risk_audit_snapshots",
        "rebalance_orders",
    }
    assert expected_tables.issubset(set(tables.keys()))


async def test_user_creation_and_portfolio_relationship(db_session: AsyncSession) -> None:
    user = UserModel(
        id="u-1",
        email="investor@investai.com",
        hashed_password="hashed_secret_123",
        investor_profile="AGGRESSIVE",
    )
    db_session.add(user)
    await db_session.commit()

    result = await db_session.execute(
        select(UserModel)
        .options(selectinload(UserModel.portfolios))
        .filter_by(email="investor@investai.com")
    )
    queried_user = result.scalars().first()
    assert queried_user is not None
    assert queried_user.investor_profile == "AGGRESSIVE"
    assert len(queried_user.portfolios) == 0


async def test_full_portfolio_holdings_and_audit_graph(db_session: AsyncSession) -> None:
    # 1. User
    user = UserModel(
        id="u-2",
        email="trader@investai.com",
        hashed_password="hashed_secret_456",
        investor_profile="MODERATE",
    )
    db_session.add(user)

    # 2. Assets (Equities / CEDEAR and Sovereign Bonds)
    aapl = AssetModel(
        ticker="AAPL",
        name="Apple Inc. CEDEAR",
        asset_type="CEDEAR",
        currency="ARS",
        sector="TECHNOLOGY",
        market="BYMA",
        cedear_ratio=Decimal("10"),
        underlying_ticker="AAPL",
    )
    al30 = AssetModel(
        ticker="AL30",
        name="Bono Soberano AL30",
        asset_type="BOND_SOVEREIGN",
        currency="ARS",
        sector="GOVERNMENT",
        market="BYMA",
    )
    db_session.add_all([aapl, al30])

    # 3. Portfolio
    portfolio = PortfolioModel(
        id="p-1",
        user_id="u-2",
        name="Cartera Modelo",
        cash_balance_ars=Decimal("50000"),
        cash_balance_usd=Decimal("100"),
    )
    db_session.add(portfolio)

    # 4. Holdings
    h1 = HoldingModel(
        portfolio_id="p-1",
        asset_ticker="AAPL",
        quantity=Decimal("15"),
        average_buy_price=Decimal("1200"),
        current_price=Decimal("1350"),
    )
    h2 = HoldingModel(
        portfolio_id="p-1",
        asset_ticker="AL30",
        quantity=Decimal("300"),
        average_buy_price=Decimal("280"),
        current_price=Decimal("310"),
    )
    db_session.add_all([h1, h2])

    # 5. Risk Audit Snapshot
    snapshot = RiskAuditSnapshotModel(
        id="snap-1",
        portfolio_id="p-1",
        compliance_status="COMPLIANT",
        total_rules_evaluated=7,
        critical_alerts_count=0,
        report_payload={"status": "OK", "evaluated_rules": ["R1", "R2"]},
        notification_status="DELIVERED",
    )
    db_session.add(snapshot)

    # 6. Rebalance Order
    order = RebalanceOrderModel(
        id="ord-1",
        portfolio_id="p-1",
        ticker="AAPL",
        side="SELL",
        current_weight=Decimal("45"),
        target_weight=Decimal("30"),
        delta_amount=Decimal("-15000"),
        estimated_shares=11,
        price_used=Decimal("1350"),
        status="PENDING",
        justification="Desvío de 15% supera banda de tolerancia (±5%).",
    )
    db_session.add(order)
    await db_session.commit()

    # Query back and verify relationships
    result = await db_session.execute(
        select(PortfolioModel)
        .options(
            selectinload(PortfolioModel.user),
            selectinload(PortfolioModel.holdings).selectinload(HoldingModel.asset),
            selectinload(PortfolioModel.risk_snapshots),
            selectinload(PortfolioModel.rebalance_orders),
        )
        .filter_by(id="p-1")
    )
    queried_port = result.scalars().first()
    assert queried_port is not None
    assert queried_port.user.email == "trader@investai.com"
    assert len(queried_port.holdings) == 2
    assert len(queried_port.risk_snapshots) == 1
    assert len(queried_port.rebalance_orders) == 1

    # Verify holding navigates to asset
    h_aapl = [h for h in queried_port.holdings if h.asset_ticker == "AAPL"][0]
    assert h_aapl.asset.name == "Apple Inc. CEDEAR"
    assert h_aapl.asset.cedear_ratio == Decimal("10")

    # Verify audit snapshot payload
    snap = queried_port.risk_snapshots[0]
    assert snap.compliance_status == "COMPLIANT"
    assert snap.report_payload["status"] == "OK"

    # Verify rebalance order
    ord_queried = queried_port.rebalance_orders[0]
    assert ord_queried.side == "SELL"
    assert ord_queried.status == "PENDING"
    assert ord_queried.estimated_shares == 11
