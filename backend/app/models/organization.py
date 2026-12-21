"""Multi-tenant B2B organization and membership ORM models (L-36, T-6.1.2)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class OrgRole(str, Enum):
    """Organization-scoped RBAC roles (ADR-0009)."""

    ORG_ADMIN = "ORG_ADMIN"
    ADVISOR = "ADVISOR"
    CLIENT = "CLIENT"
    AUDITOR = "AUDITOR"


class MembershipStatus(str, Enum):
    """Lifecycle states of an organization membership (ADR-0009)."""

    INVITED = "INVITED"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REMOVED = "REMOVED"


class OrganizationModel(Base):
    """B2B tenant entity (ALyC, wealth manager, advisory firm)."""

    __tablename__ = "organizations"
    __table_args__ = (UniqueConstraint("slug", name="uq_organizations_slug"),)

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    risk_policy: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    memberships: Mapped[list[OrgMembershipModel]] = relationship(
        "OrgMembershipModel",
        back_populates="organization",
    )


class OrgMembershipModel(Base):
    """Associates a global UserModel with an OrganizationModel, role, and optional advisor."""

    __tablename__ = "org_memberships"
    __table_args__ = (
        UniqueConstraint("organization_id", "user_id", name="uq_org_memberships_org_user"),
        UniqueConstraint("organization_id", "id", name="uq_org_memberships_org_id"),
        ForeignKeyConstraint(
            ["organization_id", "assigned_advisor_id"],
            ["org_memberships.organization_id", "org_memberships.id"],
            ondelete="RESTRICT",
            name="fk_org_memberships_org_advisor",
        ),
        CheckConstraint(
            "assigned_advisor_id IS NULL OR (org_role = 'CLIENT' AND assigned_advisor_id <> id)",
            name="advisor_only_for_client",
        ),
        Index("ix_org_memberships_user_status", "user_id", "status"),
        Index("ix_org_memberships_org_role_status", "organization_id", "org_role", "status"),
        Index("ix_org_memberships_org_advisor", "organization_id", "assigned_advisor_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
    )
    organization_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    org_role: Mapped[OrgRole] = mapped_column(
        SQLEnum(OrgRole, native_enum=False, length=20),
        nullable=False,
    )
    status: Mapped[MembershipStatus] = mapped_column(
        SQLEnum(MembershipStatus, native_enum=False, length=20),
        nullable=False,
    )
    assigned_advisor_id: Mapped[str | None] = mapped_column(
        String(36),
        nullable=True,
    )
    invited_by_user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    organization: Mapped[OrganizationModel] = relationship(
        "OrganizationModel",
        back_populates="memberships",
    )
