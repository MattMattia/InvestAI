from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.db_types import ExactNumeric

if TYPE_CHECKING:
    from app.models.asset import AssetModel
    from app.models.portfolio import PortfolioModel


class HoldingModel(Base):
    __tablename__ = "holdings"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    portfolio_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("portfolios.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    asset_ticker: Mapped[str] = mapped_column(
        String(30),
        ForeignKey("assets.ticker", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    quantity: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        nullable=False,
    )
    average_buy_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    current_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        default=Decimal("0"),
        server_default="0",
        nullable=False,
    )
    price_scale_unverified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default="1",
        nullable=False,
    )
    price_observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    portfolio: Mapped["PortfolioModel"] = relationship(
        "PortfolioModel",
        back_populates="holdings",
    )
    asset: Mapped["AssetModel"] = relationship(
        "AssetModel",
        back_populates="holdings",
    )
