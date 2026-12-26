import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.db_types import ExactNumeric

if TYPE_CHECKING:
    from app.models.cash_movement import CashMovementModel
    from app.models.holding import HoldingModel
    from app.models.rebalance_order import RebalanceOrderModel
    from app.models.risk_audit import RiskAuditSnapshotModel
    from app.models.user import UserModel


class PortfolioModel(Base):
    __tablename__ = "portfolios"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_portfolios_org_id"),
        ForeignKeyConstraint(
            ["organization_id", "user_id"],
            ["org_memberships.organization_id", "org_memberships.user_id"],
            ondelete="RESTRICT",
            name="fk_portfolios_org_user_membership",
        ),
        Index("ix_portfolios_org_user", "organization_id", "user_id"),
        Index("ix_portfolios_org_updated_at", "organization_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    organization_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(
        String(255),
        default="Portafolio Principal",
        server_default="Portafolio Principal",
        nullable=False,
    )
    investor_profile: Mapped[str] = mapped_column(
        String(50),
        default="MODERATE",
        server_default="MODERATE",
        nullable=False,
    )
    cash_balance_ars: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    cash_balance_usd: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default="1",
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    user: Mapped["UserModel"] = relationship(
        "UserModel",
        back_populates="portfolios",
    )
    holdings: Mapped[list["HoldingModel"]] = relationship(
        "HoldingModel",
        back_populates="portfolio",
        cascade="all, delete-orphan",
    )
    risk_snapshots: Mapped[list["RiskAuditSnapshotModel"]] = relationship(
        "RiskAuditSnapshotModel",
        back_populates="portfolio",
        foreign_keys="RiskAuditSnapshotModel.portfolio_id",
        cascade="all, delete-orphan",
    )
    cash_movements: Mapped[list["CashMovementModel"]] = relationship(
        "CashMovementModel",
        back_populates="portfolio",
        cascade="all, delete-orphan",
    )
    rebalance_orders: Mapped[list["RebalanceOrderModel"]] = relationship(
        "RebalanceOrderModel",
        back_populates="portfolio",
        cascade="all, delete-orphan",
    )
