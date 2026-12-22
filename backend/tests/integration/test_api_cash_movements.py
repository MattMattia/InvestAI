"""REST contract of POST /portfolios/{id}/cash-movements: balances, access control and retries."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.core.security import create_access_token
from app.models.cash_movement import CashMovementModel
from app.models.portfolio import PortfolioModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]
INITIAL_ARS = Decimal("1000")
INITIAL_USD = Decimal("50")


@dataclass(frozen=True)
class Api:
    """HTTP client bound to one seeded portfolio and one token per role."""

    client: httpx.AsyncClient
    sessions: SessionFactory
    portfolio_id: str
    headers: dict[str, dict[str, str]]

    async def move(
        self, actor: str = "owner", key: str | None = None, **overrides: Any
    ) -> httpx.Response:
        body = {"currency": "ARS", "direction": "DEPOSIT", "amount": "100", **overrides}
        return await self.client.post(
            f"/api/v1/portfolios/{self.portfolio_id}/cash-movements",
            json=body,
            headers={**self.headers[actor], "Idempotency-Key": key or str(uuid.uuid4())},
        )

    async def balances(self) -> tuple[Decimal, Decimal]:
        async with self.sessions() as session:
            row = await session.execute(
                select(PortfolioModel.cash_balance_ars, PortfolioModel.cash_balance_usd).where(
                    PortfolioModel.id == self.portfolio_id
                )
            )
            ars, usd = row.one()
            return ars, usd

    async def movement_count(self) -> int:
        async with self.sessions() as session:
            return (
                await session.execute(select(func.count()).select_from(CashMovementModel))
            ).scalar_one()


@pytest.fixture
async def api(async_client: httpx.AsyncClient, session_factory: SessionFactory) -> Api:
    roles = {
        "owner": UserRole.TRADER,
        "other": UserRole.TRADER,
        "viewer": UserRole.VIEWER,
        "admin": UserRole.ADMIN,
    }
    users = {
        name: UserModel(
            id=uuid.uuid4(),
            email=f"cash.{name}@investai.internal",
            hashed_password="unused",
            full_name=name,
            role=role,
            is_active=True,
        )
        for name, role in roles.items()
    }
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(users["owner"].id),
        name="Cash",
        cash_balance_ars=INITIAL_ARS,
        cash_balance_usd=INITIAL_USD,
    )
    async with session_factory() as session:
        session.add_all(users.values())
        await session.flush()
        session.add(portfolio)
        await session.commit()
    headers = {
        name: {"Authorization": f"Bearer {create_access_token(u.id, u.role, email=u.email)}"}
        for name, u in users.items()
    }
    return Api(async_client, session_factory, portfolio.id, headers)


async def test_movement_changes_only_its_currency(api: Api) -> None:
    deposit = await api.move(currency="USD", amount="0.10000001")
    withdrawal = await api.move(direction="WITHDRAW", amount="1000")

    assert deposit.status_code == 200, deposit.text
    assert Decimal(deposit.json()["cash_balance_usd"]) == Decimal("50.10000001")
    assert withdrawal.status_code == 200, withdrawal.text
    assert await api.balances() == (Decimal("0"), Decimal("50.10000001"))


async def test_overdraft_returns_409_and_changes_nothing(api: Api) -> None:
    response = await api.move(currency="USD", direction="WITHDRAW", amount="50.01")

    assert response.status_code == 409
    assert "Fondos insuficientes" in response.json()["error"]["message"]
    assert await api.balances() == (INITIAL_ARS, INITIAL_USD)
    assert await api.movement_count() == 0


async def test_another_users_portfolio_is_not_found(api: Api) -> None:
    response = await api.move(actor="other")

    assert response.status_code == 404
    assert await api.balances() == (INITIAL_ARS, INITIAL_USD)


async def test_viewer_is_forbidden_and_admin_is_allowed(api: Api) -> None:
    assert (await api.move(actor="viewer")).status_code == 403
    assert (await api.move(actor="admin")).status_code == 200
    assert await api.balances() == (INITIAL_ARS + 100, INITIAL_USD)


async def test_retry_with_the_same_key_applies_once(api: Api) -> None:
    key = str(uuid.uuid4())

    first = await api.move(key=key)
    retry = await api.move(key=key, amount="100.00")

    assert (first.status_code, retry.status_code) == (200, 200)
    assert Decimal(retry.json()["cash_balance_ars"]) == INITIAL_ARS + 100
    assert await api.balances() == (INITIAL_ARS + 100, INITIAL_USD)
    assert await api.movement_count() == 1


async def test_retry_of_a_withdrawal_that_emptied_the_cash_is_not_an_overdraft(api: Api) -> None:
    key = str(uuid.uuid4())

    for _ in range(2):
        response = await api.move(key=key, direction="WITHDRAW", amount="1000")
        assert response.status_code == 200, response.text

    assert await api.balances() == (Decimal("0"), INITIAL_USD)


@pytest.mark.parametrize(
    "change", [{"amount": "101"}, {"direction": "WITHDRAW"}, {"currency": "USD"}]
)
async def test_key_reused_for_another_movement_is_rejected(api: Api, change: dict) -> None:
    key = str(uuid.uuid4())
    await api.move(key=key)

    response = await api.move(key=key, **change)

    assert response.status_code == 422
    assert await api.balances() == (INITIAL_ARS + 100, INITIAL_USD)


async def test_different_keys_are_different_movements(api: Api) -> None:
    await api.move()
    await api.move()

    assert await api.balances() == (INITIAL_ARS + 200, INITIAL_USD)


@pytest.mark.parametrize(
    "body",
    [
        {"amount": "0"},
        {"amount": "-5"},
        {"amount": "NaN"},
        {"amount": "0.000000001"},
        {"amount": "999999999999"},
        {"currency": "USD_MEP"},
        {"direction": "TRANSFER"},
        {"cash_balance_ars": "1"},
    ],
)
async def test_invalid_movement_is_rejected(api: Api, body: dict) -> None:
    response = await api.move(**body)

    assert response.status_code == 422, response.text
    assert await api.balances() == (INITIAL_ARS, INITIAL_USD)


async def test_idempotency_key_is_required(api: Api) -> None:
    response = await api.client.post(
        f"/api/v1/portfolios/{api.portfolio_id}/cash-movements",
        json={"currency": "ARS", "direction": "DEPOSIT", "amount": "1"},
        headers=api.headers["owner"],
    )

    assert response.status_code == 422
    assert await api.balances() == (INITIAL_ARS, INITIAL_USD)


async def test_deleting_the_portfolio_removes_its_movements(api: Api) -> None:
    await api.move()

    response = await api.client.delete(
        f"/api/v1/portfolios/{api.portfolio_id}", headers=api.headers["owner"]
    )

    assert response.status_code == 200, response.text
    assert await api.movement_count() == 0
