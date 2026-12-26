"""
Per-user idempotency service for write endpoints (L-08c, OBS-G1-08b/c).

Uses dialect-native ``INSERT ... ON CONFLICT (user_id, idempotency_key) DO NOTHING RETURNING id``
without ``SAVEPOINT`` or ``IntegrityError`` catching so PostgreSQL serializes concurrent
duplicates on the unique index and SQLite never commits prematurely on savepoint release.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.order import OrderType
from app.models.idempotency import IdempotencyRecordModel

if TYPE_CHECKING:
    from app.schemas.portfolio import PortfolioCreate
    from app.schemas.risk import RebalanceRequest

IDEMPOTENCY_KEY_REUSE_DETAIL = "La Idempotency-Key ya se usó para otra operación."
_QUANT_8 = Decimal("0.00000001")


@dataclass(frozen=True, slots=True)
class IdempotencyClaim:
    """Result of claiming an ``Idempotency-Key`` for a user."""

    record_id: str | None
    replayed_status: int | None = None
    replayed_payload: dict[str, Any] | None = None

    @property
    def is_replay(self) -> bool:
        return self.record_id is None


def _canonicalize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return f"{value.quantize(_QUANT_8, rounding=ROUND_HALF_UP):f}"
    if isinstance(value, Enum):
        return _canonicalize(value.value)
    if isinstance(value, Mapping):
        return {str(k): _canonicalize(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_canonicalize(v) for v in value]
    return value


def compute_request_hash(fields: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of canonical JSON with sorted keys, uppercase tickers, and 8dp Decimals."""
    serialized = json.dumps(
        _canonicalize(dict(fields)),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def hash_portfolio_create(payload: PortfolioCreate) -> str:
    holdings_data: list[dict[str, Any]] | None = None
    if payload.holdings is not None:
        holdings_data = [
            {
                "ticker": item.ticker.strip().upper(),
                "quantity": item.quantity,
                "average_buy_price": item.average_buy_price,
                "current_price": item.current_price,
                "currency": item.currency,
                "market": item.market,
                "asset_type": item.asset_type,
                "sector": item.sector,
            }
            for item in payload.holdings
        ]
    return compute_request_hash(
        {
            "name": payload.name,
            "investor_profile": payload.investor_profile,
            "cash_balance_ars": payload.cash_balance_ars,
            "cash_balance_usd": payload.cash_balance_usd,
            "holdings": holdings_data,
        }
    )


def hash_order_create(payload: Any) -> str:
    """Hash OrderCreateRequest excluding currency and setting price=None for MARKET orders."""
    order_type = payload.order_type
    effective_price = None if order_type == OrderType.MARKET else payload.price
    return compute_request_hash(
        {
            "portfolio_id": payload.portfolio_id,
            "ticker": payload.ticker.strip().upper(),
            "side": payload.side,
            "order_type": order_type,
            "quantity": payload.quantity,
            "price": effective_price,
            "justification": payload.justification,
        }
    )


def hash_rebalance_request(portfolio_id: str, payload: RebalanceRequest) -> str:
    targets_data: list[dict[str, Any]] | None = None
    if payload.targets is not None:
        targets_data = [
            {
                "ticker": t.ticker.strip().upper(),
                "target_weight": t.target_weight,
                "tolerance_band": t.tolerance_band,
            }
            for t in payload.targets
        ]
    custom_prices_data: dict[str, Decimal] | None = None
    if payload.custom_prices is not None:
        custom_prices_data = {k.strip().upper(): v for k, v in payload.custom_prices.items()}
    return compute_request_hash(
        {
            "portfolio_id": str(portfolio_id),
            "targets": targets_data,
            "strategy": payload.strategy,
            "tolerance_band": payload.tolerance_band,
            "custom_prices": custom_prices_data,
            "fx_ccl": payload.fx_ccl,
            "include_hold": payload.include_hold,
        }
    )


async def claim_idempotency_key(
    db: AsyncSession,
    *,
    user_id: str,
    organization_id: str | None,
    scope: str,
    idempotency_key: str,
    request_hash: str,
) -> IdempotencyClaim:
    """
    Atomically claim ``(user_id, idempotency_key)`` or return the stored replay.

    Raises HTTP 422 if the key was already committed for a different ``(scope, request_hash)``.
    """
    dialect = db.get_bind().dialect.name
    insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert
    stmt = (
        insert_fn(IdempotencyRecordModel)
        .values(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            user_id=str(user_id),
            scope=scope,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            response_status=None,
            response_payload=None,
            created_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=["user_id", "idempotency_key"])
        .returning(IdempotencyRecordModel.id)
    )
    claimed_id = (await db.execute(stmt)).scalar_one_or_none()
    if claimed_id is not None:
        return IdempotencyClaim(record_id=str(claimed_id))

    existing = (
        await db.execute(
            select(IdempotencyRecordModel).where(
                IdempotencyRecordModel.user_id == str(user_id),
                IdempotencyRecordModel.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one()

    if (existing.scope, existing.request_hash) != (scope, request_hash):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=IDEMPOTENCY_KEY_REUSE_DETAIL,
        )

    return IdempotencyClaim(
        record_id=None,
        replayed_status=existing.response_status,
        replayed_payload=existing.response_payload,
    )


async def finalize_idempotency_record(
    db: AsyncSession,
    *,
    record_id: str,
    status_code: int,
    payload: BaseModel,
) -> None:
    """Persist the final HTTP status and JSON response payload in the open transaction."""
    await db.execute(
        update(IdempotencyRecordModel)
        .where(IdempotencyRecordModel.id == record_id)
        .values(
            response_status=status_code,
            response_payload=payload.model_dump(mode="json"),
        )
    )
    await db.flush()
