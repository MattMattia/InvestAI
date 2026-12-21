"""Integration tests for the T-6.1.2 retail_portfolio_scope() bridge guard and risk snapshot org copy."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.api.v1.endpoints.risk import evaluate_portfolio_risk
from app.core.security import create_access_token, get_password_hash
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.organization import (
    MembershipStatus,
    OrganizationModel,
    OrgMembershipModel,
    OrgRole,
)
from app.models.portfolio import PortfolioModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.risk_audit import RiskAuditSnapshotModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from app.services.portfolio_reconciliation_service import (
    PortfolioReconciliationService,
    ReconciliationPortfolioNotFoundError,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class BridgeFixture:
    owner_user: UserModel
    admin_user: UserModel
    owner_headers: dict[str, str]
    admin_headers: dict[str, str]
    org_id: str
    b2b_portfolio_id: str
    retail_portfolio_id: str
    b2b_holding_id: int
    b2b_pending_order_id: str
    b2b_executed_order_id: str
    retail_pending_order_id: str
    b2b_snapshot_id: str
    retail_holding_id: int
    retail_executed_order_id: str


def _bearer(user: UserModel) -> dict[str, str]:
    token = create_access_token(user.id, user.role, email=user.email)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def bridge_data(session_factory: SessionFactory) -> BridgeFixture:
    pw_hash = get_password_hash("BridgeGuardPass!2026", rounds=4)
    now = datetime.now(UTC)

    owner = UserModel(
        id=uuid.uuid4(),
        email="b2b.client.trader@investai.internal",
        hashed_password=pw_hash,
        full_name="Client Trader",
        role=UserRole.TRADER,
        is_active=True,
    )
    admin = UserModel(
        id=uuid.uuid4(),
        email="platform.admin@investai.internal",
        hashed_password=pw_hash,
        full_name="Platform Admin",
        role=UserRole.ADMIN,
        is_active=True,
    )
    org = OrganizationModel(
        id=str(uuid.uuid4()),
        name="ALyC Demo",
        slug=f"alyc-{uuid.uuid4().hex[:8]}",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    membership = OrgMembershipModel(
        id=str(uuid.uuid4()),
        organization_id=org.id,
        user_id=str(owner.id),
        org_role=OrgRole.CLIENT,
        status=MembershipStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    asset = AssetModel(
        ticker="GGAL",
        name="Grupo Financiero Galicia",
        asset_type="STOCK",
        currency="ARS",
        sector="FINANCIALS",
        market="BYMA",
    )
    b2b_portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(owner.id),
        organization_id=org.id,
        name="B2B Mandato",
        investor_profile="MODERATE",
        cash_balance_ars=Decimal("500000.00000000"),
        cash_balance_usd=Decimal("1000.00000000"),
        updated_at=now,
    )
    retail_portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(owner.id),
        organization_id=None,
        name="Retail Personal",
        investor_profile="MODERATE",
        cash_balance_ars=Decimal("200000.00000000"),
        cash_balance_usd=Decimal("500.00000000"),
        updated_at=now,
    )

    async with session_factory() as session:
        session.add_all([owner, admin, org, asset])
        await session.flush()
        session.add(membership)
        await session.flush()
        session.add_all([b2b_portfolio, retail_portfolio])
        await session.flush()

        b2b_holding = HoldingModel(
            portfolio_id=b2b_portfolio.id,
            asset_ticker="GGAL",
            quantity=Decimal("100.00000000"),
            average_buy_price=Decimal("4000.00000000"),
            current_price=Decimal("4500.00000000"),
        )
        b2b_pending = RebalanceOrderModel(
            id=str(uuid.uuid4()),
            portfolio_id=b2b_portfolio.id,
            ticker="GGAL",
            side="BUY",
            currency="ARS",
            current_weight=Decimal("0.50000000"),
            target_weight=Decimal("0.60000000"),
            delta_amount=Decimal("45000.00000000"),
            estimated_shares=10,
            price_used=Decimal("4500.00000000"),
            status="PENDING",
            justification="B2B pending order",
            created_at=now,
        )
        b2b_executed = RebalanceOrderModel(
            id=str(uuid.uuid4()),
            portfolio_id=b2b_portfolio.id,
            ticker="GGAL",
            side="BUY",
            currency="ARS",
            current_weight=Decimal("0.40000000"),
            target_weight=Decimal("0.50000000"),
            delta_amount=Decimal("45000.00000000"),
            estimated_shares=10,
            price_used=Decimal("4500.00000000"),
            status="EXECUTED",
            justification="B2B executed order",
            created_at=now,
        )
        retail_pending = RebalanceOrderModel(
            id=str(uuid.uuid4()),
            portfolio_id=retail_portfolio.id,
            ticker="GGAL",
            side="BUY",
            currency="ARS",
            current_weight=Decimal("0.00000000"),
            target_weight=Decimal("0.10000000"),
            delta_amount=Decimal("4500.00000000"),
            estimated_shares=1,
            price_used=Decimal("4500.00000000"),
            status="PENDING",
            justification="Retail pending order",
            created_at=now,
        )
        retail_holding = HoldingModel(
            portfolio_id=retail_portfolio.id,
            asset_ticker="GGAL",
            quantity=Decimal("100.00000000"),
            average_buy_price=Decimal("4000.00000000"),
            current_price=Decimal("4500.00000000"),
        )
        retail_executed = RebalanceOrderModel(
            id=str(uuid.uuid4()),
            portfolio_id=retail_portfolio.id,
            ticker="GGAL",
            side="BUY",
            currency="ARS",
            current_weight=Decimal("0.00000000"),
            target_weight=Decimal("0.10000000"),
            delta_amount=Decimal("4500.00000000"),
            estimated_shares=1,
            price_used=Decimal("4500.00000000"),
            status="EXECUTED",
            justification="Retail executed order",
            created_at=now,
        )
        b2b_snap = RiskAuditSnapshotModel(
            id=str(uuid.uuid4()),
            portfolio_id=b2b_portfolio.id,
            organization_id=org.id,
            compliance_status="PASS",
            total_rules_evaluated=5,
            critical_alerts_count=0,
            report_payload={"ok": True},
            notification_status="EVALUATED",
            created_at=now,
        )
        session.add_all([b2b_holding, b2b_pending, b2b_executed, b2b_snap])
        session.add_all([retail_holding, retail_pending, retail_executed])
        await session.commit()
        await session.refresh(b2b_holding)
        await session.refresh(retail_holding)
        holding_id = b2b_holding.id
        retail_holding_id = retail_holding.id

    return BridgeFixture(
        owner_user=owner,
        admin_user=admin,
        owner_headers=_bearer(owner),
        admin_headers=_bearer(admin),
        org_id=org.id,
        b2b_portfolio_id=b2b_portfolio.id,
        retail_portfolio_id=retail_portfolio.id,
        b2b_holding_id=holding_id,
        b2b_pending_order_id=b2b_pending.id,
        b2b_executed_order_id=b2b_executed.id,
        retail_pending_order_id=retail_pending.id,
        b2b_snapshot_id=b2b_snap.id,
        retail_holding_id=retail_holding_id,
        retail_executed_order_id=retail_executed.id,
    )


async def _b2b_state_snapshot(session_factory: SessionFactory, data: BridgeFixture) -> tuple:
    async with session_factory() as session:
        p = (
            await session.execute(
                select(PortfolioModel).where(PortfolioModel.id == data.b2b_portfolio_id)
            )
        ).scalar_one()
        holdings = (
            (
                await session.execute(
                    select(HoldingModel).where(HoldingModel.portfolio_id == data.b2b_portfolio_id)
                )
            )
            .scalars()
            .all()
        )
        orders = (
            (
                await session.execute(
                    select(RebalanceOrderModel)
                    .where(RebalanceOrderModel.portfolio_id == data.b2b_portfolio_id)
                    .order_by(RebalanceOrderModel.id)
                )
            )
            .scalars()
            .all()
        )
        snaps = (
            (
                await session.execute(
                    select(RiskAuditSnapshotModel).where(
                        RiskAuditSnapshotModel.portfolio_id == data.b2b_portfolio_id
                    )
                )
            )
            .scalars()
            .all()
        )
        return (
            p.name,
            p.cash_balance_ars,
            p.cash_balance_usd,
            p.updated_at,
            [(h.asset_ticker, h.quantity, h.average_buy_price, h.current_price) for h in holdings],
            [(o.id, o.status) for o in orders],
            len(snaps),
        )


def _scoped_requests(
    portfolio_id: str, holding_id: int, pending_order_id: str, executed_order_id: str
) -> list[tuple[str, str, dict[str, Any]]]:
    """Every retail request that reaches a portfolio or order by ID (spec 02, section 5)."""
    portfolio = f"/api/v1/portfolios/{portfolio_id}"
    orders = "/api/v1/orders"
    csv_file = {"file": ("report.csv", b"Ticker,Cantidad,Precio\nGGAL,50,4500\n", "text/csv")}
    return [
        ("GET", portfolio, {}),
        ("PATCH", portfolio, {"json": {"name": "Renamed"}}),
        (
            "POST",
            f"{portfolio}/holdings",
            {"json": {"ticker": "GGAL", "quantity": "1", "average_buy_price": "4500"}},
        ),
        ("POST", f"{portfolio}/upload", {"files": csv_file}),
        (
            "POST",
            "/api/v1/ingestion/upload-report",
            {"data": {"portfolio_id": portfolio_id}, "files": csv_file},
        ),
        ("GET", f"{portfolio}/evaluate", {}),
        ("GET", f"{portfolio}/snapshots", {}),
        (
            "POST",
            f"{portfolio}/rebalance",
            {
                "params": {"dry_run": "true"},
                "json": {"targets": [{"ticker": "GGAL", "target_weight": "100"}]},
            },
        ),
        ("POST", f"{portfolio}/optimize/minimum-variance", {"json": {}}),
        ("POST", f"{portfolio}/optimize/risk-parity", {"json": {}}),
        ("POST", f"{portfolio}/tail-risk", {"json": {}}),
        (
            "POST",
            "/api/v1/backtest/run",
            {
                "json": {
                    "portfolio_id": portfolio_id,
                    "tickers": ["GGAL"],
                    "start_date": "2024-01-01",
                    "end_date": "2024-06-01",
                    "initial_capital": 100000,
                }
            },
        ),
        ("GET", orders, {"params": {"portfolio_id": portfolio_id}}),
        (
            "POST",
            orders,
            {
                "json": {
                    "portfolio_id": portfolio_id,
                    "ticker": "GGAL",
                    "side": "BUY",
                    "quantity": 1,
                    "price": "4500",
                }
            },
        ),
        ("GET", f"{orders}/{pending_order_id}", {}),
        ("POST", f"{orders}/{executed_order_id}/execute", {}),
        ("POST", f"{orders}/{pending_order_id}/execute", {}),
        ("POST", f"{orders}/{pending_order_id}/cancel", {}),
        ("PATCH", f"{orders}/{pending_order_id}", {"json": {"new_state": "CANCELLED"}}),
        # Destructive requests go last so the retail control keeps its rows until then.
        ("DELETE", f"{portfolio}/holdings/{holding_id}", {}),
        ("DELETE", portfolio, {}),
    ]


async def test_b2b_portfolio_and_orders_hidden_from_owner_trader_and_admin(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    bridge_data: BridgeFixture,
) -> None:
    """Owner TRADER and external ADMIN get 404 on every request, and listings omit B2B rows."""
    state_before = await _b2b_state_snapshot(session_factory, bridge_data)

    for actor, headers in (
        ("owner_trader", bridge_data.owner_headers),
        ("external_admin", bridge_data.admin_headers),
    ):
        listed = await async_client.get("/api/v1/portfolios", headers=headers)
        assert listed.status_code == 200, actor
        assert {item["id"] for item in listed.json()} == {bridge_data.retail_portfolio_id}, actor

        listed = await async_client.get("/api/v1/orders", headers=headers)
        assert listed.status_code == 200, actor
        assert {item["id"] for item in listed.json()} == {
            bridge_data.retail_pending_order_id,
            bridge_data.retail_executed_order_id,
        }, actor

        for method, url, kwargs in _scoped_requests(
            bridge_data.b2b_portfolio_id,
            bridge_data.b2b_holding_id,
            bridge_data.b2b_pending_order_id,
            bridge_data.b2b_executed_order_id,
        ):
            response = await async_client.request(method, url, headers=headers, **kwargs)
            assert response.status_code == 404, (actor, method, url, response.text)

    assert await _b2b_state_snapshot(session_factory, bridge_data) == state_before


async def test_scoped_requests_reach_the_same_resources_in_a_retail_portfolio(
    async_client: httpx.AsyncClient,
    bridge_data: BridgeFixture,
) -> None:
    """Control: the same requests never return 404 on a personal portfolio, so the 404s above
    come from the guard and not from a wrong route or a missing row."""
    for method, url, kwargs in _scoped_requests(
        bridge_data.retail_portfolio_id,
        bridge_data.retail_holding_id,
        bridge_data.retail_pending_order_id,
        bridge_data.retail_executed_order_id,
    ):
        response = await async_client.request(
            method, url, headers=bridge_data.owner_headers, **kwargs
        )
        assert response.status_code != 404, (method, url, response.text)
        assert response.status_code < 500, (method, url, response.text)


async def test_reconciliation_service_rejects_b2b_portfolio_with_or_without_user_id(
    session_factory: SessionFactory,
    bridge_data: BridgeFixture,
) -> None:
    """_load_owned_portfolio must reject B2B portfolios both for owner and when user_id=None."""
    svc = PortfolioReconciliationService()
    async with session_factory() as session:
        with pytest.raises(ReconciliationPortfolioNotFoundError):
            await svc._load_owned_portfolio(
                session, bridge_data.b2b_portfolio_id, bridge_data.owner_user.id
            )
        with pytest.raises(ReconciliationPortfolioNotFoundError):
            await svc._load_owned_portfolio(session, bridge_data.b2b_portfolio_id, None)

        # Retail portfolio still loads cleanly
        retail = await svc._load_owned_portfolio(
            session, bridge_data.retail_portfolio_id, bridge_data.owner_user.id
        )
        assert retail.id == bridge_data.retail_portfolio_id


async def test_risk_evaluate_copies_portfolio_organization_id_onto_snapshot(
    session_factory: SessionFactory,
    bridge_data: BridgeFixture,
) -> None:
    """risk.py must copy portfolio_model.organization_id into RiskAuditSnapshotModel."""
    async with session_factory() as session:
        b2b_portfolio = (
            await session.execute(
                select(PortfolioModel)
                .where(PortfolioModel.id == bridge_data.b2b_portfolio_id)
                .options(selectinload(PortfolioModel.holdings).selectinload(HoldingModel.asset))
            )
        ).scalar_one()

        with patch(
            "app.api.v1.endpoints.risk.get_user_portfolio_or_404",
            new=AsyncMock(return_value=b2b_portfolio),
        ):
            response = await evaluate_portfolio_risk(
                id=b2b_portfolio.id,
                current_user=bridge_data.owner_user,
                db=session,
                fx_ccl=Decimal("1300"),
            )
        await session.commit()

        snap = (
            await session.execute(
                select(RiskAuditSnapshotModel).where(
                    RiskAuditSnapshotModel.id == response.snapshot_id
                )
            )
        ).scalar_one()
        assert snap.organization_id == bridge_data.org_id
