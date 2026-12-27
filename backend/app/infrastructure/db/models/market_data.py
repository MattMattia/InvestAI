"""
Modelo relacional para series temporales de mercado OHLCV (Módulo 6 / L-09 TimescaleDB).
Clave primaria compuesta (ticker, timeframe, timestamp), precios ExactNumeric(20, 8)
y clasificación de sesión de mercado.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.db_types import ExactNumeric


class MarketBarModel(Base):
    """
    Entidad relacional de barra OHLCV histórica en base de datos (hypertable en TimescaleDB).
    """

    __tablename__ = "market_bars"
    __table_args__ = (
        CheckConstraint(
            "session_type IN ('CORE', 'PRE_MARKET', 'POST_MARKET', 'OVERNIGHT', "
            "'CONTINUOUS_24X7', 'CLOSED')",
            name="session_type_valid",
        ),
        Index("ix_market_bars_ticker_timestamp", "ticker", "timestamp"),
    )

    ticker: Mapped[str] = mapped_column(
        String(30),
        primary_key=True,
    )
    timeframe: Mapped[str] = mapped_column(
        String(10),
        primary_key=True,
        default="1d",
        server_default="1d",
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        primary_key=True,
    )
    open_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        nullable=False,
    )
    high_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        nullable=False,
    )
    low_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        nullable=False,
    )
    close_price: Mapped[Decimal] = mapped_column(
        ExactNumeric(),
        nullable=False,
    )
    volume: Mapped[Decimal] = mapped_column(
        Numeric(24, 4),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
    )
    vwap: Mapped[Decimal | None] = mapped_column(
        ExactNumeric(),
        nullable=True,
        default=None,
    )
    session_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="CORE",
        server_default="CORE",
    )
