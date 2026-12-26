"""
Concurrent writers of portfolio cash and holdings on PostgreSQL.

Each request gets its own committed session on ``test_engine``, because the harness
``session_factory`` runs every session of a test on one connection (ADR-0007). The interleaving is deterministic: the first request runs and
keeps its transaction open, the second one starts, and the first commits only once PostgreSQL
reports the second as blocked (``pg_blocking_pids``) or the second has already finished.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.api.v1.endpoints.holdings import add_or_update_holding, delete_holding
from app.api.v1.endpoints.imports import upload_portfolio_file
from app.api.v1.endpoints.orders import (
    OrderTransitionRequest,
    cancel_order,
    execute_order,
    transition_order_state,
)
from app.api.v1.endpoints.portfolios import (
    create_cash_movement,
    delete_portfolio,
    update_portfolio,
)
from app.domain.models.fx import Currency
from app.domain.models.order import OrderState
from app.domain.services.cash_movement import CashDirection
from app.domain.services.data_freshness import FreshnessPolicy
from app.domain.services.ingestion.data_cleaning_pipeline import CleanHoldingRecord
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.domain.services.order_settlement import settle_order
from app.domain.services.portfolio_reconciliation import ReconciliationMode
from app.domain.services.session_manager import ART_TZ
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.portfolio import PortfolioModel
from app.models.rebalance_order import RebalanceOrderModel
from app.models.user import UserModel
from app.schemas.portfolio import CashMovementCreate, HoldingUpsert, PortfolioUpdate
from app.schemas.user import UserRole
from app.services.portfolio_reconciliation_service import PortfolioReconciliationService
from app.services.portfolio_service import get_user_portfolio_or_404
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

pytestmark = [pytest.mark.integration, pytest.mark.postgres_only]

PRICE = Decimal("100")
INITIAL_CASH = Decimal("100000")
TIMEOUT_SECONDS = 15

Operation = Callable[[AsyncSession], Awaitable[Any]]


def _cash_after_buys(*quantities: int) -> Decimal:
    cash = INITIAL_CASH
    for quantity in quantities:
        cash = settle_order(
            side="BUY",
            quantity=quantity,
            price=PRICE,
            cash=cash,
            held_quantity=Decimal("0"),
            held_average_price=Decimal("0"),
        ).new_cash
    return cash


@dataclass(frozen=True)
class Account:
    """One committed trader, asset and portfolio, plus the engine that reaches them."""

    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    user: UserModel
    portfolio_id: str
    ticker: str

    async def add_order(self, quantity: int, status: str = "PENDING", side: str = "BUY") -> str:
        order = RebalanceOrderModel(
            id=str(uuid.uuid4()),
            portfolio_id=self.portfolio_id,
            ticker=self.ticker,
            side=side,
            currency="ARS",
            current_weight=Decimal("0"),
            target_weight=Decimal("0"),
            delta_amount=PRICE * quantity,
            estimated_shares=quantity,
            price_used=PRICE,
            status=status,
            justification="Concurrency test",
        )
        async with self.sessions.begin() as session:
            session.add(order)
        return order.id

    async def add_holding(self, quantity: int) -> int:
        holding = HoldingModel(
            portfolio_id=self.portfolio_id,
            asset_ticker=self.ticker,
            quantity=Decimal(quantity),
            average_buy_price=PRICE,
            current_price=PRICE,
        )
        async with self.sessions.begin() as session:
            session.add(holding)
        return holding.id

    async def cash(self) -> Decimal:
        async with self.sessions() as session:
            return (
                await session.execute(
                    select(PortfolioModel.cash_balance_ars).where(
                        PortfolioModel.id == self.portfolio_id
                    )
                )
            ).scalar_one()

    async def quantities(self) -> list[Decimal]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(HoldingModel.quantity).where(HoldingModel.portfolio_id == self.portfolio_id)
            )
            return list(rows.scalars())

    async def order_status(self, order_id: str) -> str:
        async with self.sessions() as session:
            return (
                await session.execute(
                    select(RebalanceOrderModel.status).where(RebalanceOrderModel.id == order_id)
                )
            ).scalar_one()

    def execute(self, order_id: str) -> Operation:
        return lambda db: execute_order(order_id, self.user, db)

    def fill(self, order_id: str) -> Operation:
        payload = OrderTransitionRequest(new_state=OrderState.FILLED)
        return lambda db: transition_order_state(order_id, payload, self.user, db)

    def cancel(self, order_id: str) -> Operation:
        return lambda db: cancel_order(order_id, self.user, db)

    def move_cash(self, direction: CashDirection, amount: Decimal, key: str) -> Operation:
        payload = CashMovementCreate(currency=Currency.ARS, direction=direction, amount=amount)
        return lambda db: create_cash_movement(self.portfolio_id, payload, self.user, db, key)


@pytest.fixture
async def account(
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[Account, None]:
    # Same session options as app.core.database.AsyncSessionLocal.
    sessions = async_sessionmaker(test_engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    ticker = f"LK{suffix.upper()}"
    open_utc = datetime(2026, 12, 22, 14, 0, 0, tzinfo=ART_TZ).astimezone(UTC)
    monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: open_utc))
    monkeypatch.setattr(PublicMarket10YProvider, "FRESHNESS_POLICY", FreshnessPolicy())
    monkeypatch.setattr(
        PublicMarket10YProvider,
        "_REAL_PRICES",
        {
            ticker: {
                "price": float(PRICE),
                "previous_close": float(PRICE),
                "source": "YAHOO_LIVE",
                "observed_at": open_utc.isoformat(),
                "market_time": open_utc.isoformat(),
            }
        },
    )
    user = UserModel(
        id=uuid.uuid4(),
        email=f"lock_{suffix}@investai.com",
        hashed_password="unused",
        full_name="Lock Owner",
        role=UserRole.TRADER,
        is_active=True,
    )
    portfolio = PortfolioModel(
        id=str(uuid.uuid4()),
        user_id=str(user.id),
        name="Lock Portfolio",
        cash_balance_ars=INITIAL_CASH,
    )
    asset = AssetModel(ticker=ticker, name=ticker, asset_type="STOCK", currency="ARS")
    try:
        async with sessions.begin() as session:
            session.add_all([user, asset])
            await session.flush()
            session.add(portfolio)
        yield Account(test_engine, sessions, user, portfolio.id, ticker)
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(PortfolioModel).where(PortfolioModel.id == portfolio.id))
            await session.execute(delete(AssetModel).where(AssetModel.ticker == ticker))
            await session.execute(delete(UserModel).where(UserModel.id == user.id))


async def _run_request(session: AsyncSession, operation: Operation) -> Any:
    """Same commit and rollback contract as ``get_db_session``."""
    try:
        result = await operation(session)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def _wait_blocked_or_done(engine: AsyncEngine, pid: int, task: asyncio.Task[Any]) -> None:
    query = text("SELECT cardinality(pg_blocking_pids(:pid)) > 0")
    async with asyncio.timeout(TIMEOUT_SECONDS), engine.connect() as observer:
        while not task.done():
            if (await observer.execute(query, {"pid": pid})).scalar_one():
                return


async def _backend_pid(session: AsyncSession) -> int:
    return (await session.execute(select(func.pg_backend_pid()))).scalar_one()


async def _overlap(account: Account, first: Operation, second: Operation) -> Any:
    """Run ``second`` while ``first`` is uncommitted; return the result or HTTP error of second."""
    async with account.sessions() as session_a, account.sessions() as session_b:
        await first(session_a)
        pid = await _backend_pid(session_b)
        task = asyncio.create_task(_run_request(session_b, second))
        try:
            await _wait_blocked_or_done(account.engine, pid, task)
            await session_a.commit()
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return (await asyncio.gather(task, return_exceptions=True))[0]
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _assert_http_error(outcome: Any, status_code: int) -> None:
    assert isinstance(outcome, HTTPException), outcome
    assert outcome.status_code == status_code


class TestOrderSettlement:
    @pytest.mark.parametrize("held", [0, 10])
    async def test_two_orders_on_one_portfolio_keep_both_updates(
        self, account: Account, held: int
    ) -> None:
        if held:
            await account.add_holding(held)
        first, second = await account.add_order(3), await account.add_order(5)

        outcome = await _overlap(account, account.execute(first), account.execute(second))

        assert outcome.status == "EXECUTED"
        assert await account.cash() == _cash_after_buys(3, 5)
        assert await account.quantities() == [Decimal(held + 8)]

    async def test_same_order_executed_twice_settles_once(self, account: Account) -> None:
        order_id = await account.add_order(3)

        outcome = await _overlap(account, account.execute(order_id), account.execute(order_id))

        assert outcome.status == "EXECUTED"
        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("3")]

    async def test_order_read_before_commit_and_holdings_after_settles_once(
        self, account: Account
    ) -> None:
        """
        A queued table lock on holdings parks the second request between its order read and its
        holdings read, so it sees the order as pending and the position already settled.
        """
        await account.add_holding(10)
        order_id = await account.add_order(3)
        lock_holdings = text("LOCK TABLE holdings IN ACCESS EXCLUSIVE MODE")

        async with (
            account.sessions() as session_a,
            account.sessions() as session_b,
            account.sessions() as gate,
        ):
            await account.execute(order_id)(session_a)
            gate_pid, pid_b = await _backend_pid(gate), await _backend_pid(session_b)
            gate_task = asyncio.create_task(gate.execute(lock_holdings))
            await _wait_blocked_or_done(account.engine, gate_pid, gate_task)
            task = asyncio.create_task(_run_request(session_b, account.execute(order_id)))
            await _wait_blocked_or_done(account.engine, pid_b, task)

            await session_a.commit()
            async with asyncio.timeout(TIMEOUT_SECONDS):
                await gate_task
                await gate.rollback()
                await task

        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("13")]

    async def test_same_order_filled_twice_settles_once(self, account: Account) -> None:
        order_id = await account.add_order(3, status=OrderState.SUBMITTED.value)

        outcome = await _overlap(account, account.fill(order_id), account.fill(order_id))

        _assert_http_error(outcome, 409)
        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("3")]

    async def test_cancel_cannot_overwrite_a_settled_order(self, account: Account) -> None:
        order_id = await account.add_order(3)

        outcome = await _overlap(account, account.execute(order_id), account.cancel(order_id))

        _assert_http_error(outcome, 400)
        assert await account.order_status(order_id) == "EXECUTED"
        assert await account.cash() == _cash_after_buys(3)

    async def test_execute_cannot_settle_a_cancelled_order(self, account: Account) -> None:
        order_id = await account.add_order(3)

        outcome = await _overlap(account, account.cancel(order_id), account.execute(order_id))

        _assert_http_error(outcome, 400)
        assert await account.order_status(order_id) == "CANCELLED"
        assert await account.cash() == INITIAL_CASH
        assert await account.quantities() == []

    async def test_price_expiring_while_waiting_for_lock_rejects_with_409(
        self, account: Account, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        While a second execution waits on the portfolio row lock, the real price ages past TTL.
        Because the server reads the quote AFTER acquiring the lock, the waiting execution sees
        STALE and rejects with 409 without mutating cash, holdings, or order status.
        """
        first_id = await account.add_order(3)
        second_id = await account.add_order(4)
        base_utc = datetime(2026, 12, 22, 14, 0, 0, tzinfo=ART_TZ).astimezone(UTC)
        clock_now = [base_utc]
        monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: clock_now[0]))
        PublicMarket10YProvider._REAL_PRICES[account.ticker]["observed_at"] = base_utc.isoformat()
        PublicMarket10YProvider._REAL_PRICES[account.ticker]["market_time"] = base_utc.isoformat()

        async with account.sessions() as session_a, account.sessions() as session_b:
            await account.execute(first_id)(session_a)
            pid = await _backend_pid(session_b)
            task = asyncio.create_task(_run_request(session_b, account.execute(second_id)))
            try:
                await _wait_blocked_or_done(account.engine, pid, task)
                # Price expires past 600s TTL while session_b is blocked waiting on the lock
                clock_now[0] = base_utc + timedelta(seconds=601)
                await session_a.commit()
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        _assert_http_error(outcome, 409)
        assert "desactualizada" in str(outcome.detail)
        assert await account.order_status(first_id) == "EXECUTED"
        assert await account.order_status(second_id) == "PENDING"
        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("3")]

    async def test_market_closing_while_waiting_for_lock_rejects_with_409(
        self, account: Account, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        While a second execution waits on the portfolio row lock, BYMA transitions to CLOSED
        (17:59:30 -> 18:01:00 ART). Because session state is evaluated AFTER acquiring the lock,
        the waiting execution rejects with 409 (closed market) without mutating state.
        """
        first_id = await account.add_order(3)
        second_id = await account.add_order(4)
        before_close = datetime(2026, 12, 22, 17, 59, 30, tzinfo=ART_TZ).astimezone(UTC)
        after_close = datetime(2026, 12, 22, 18, 1, 0, tzinfo=ART_TZ).astimezone(UTC)
        clock_now = [before_close]
        monkeypatch.setattr(PublicMarket10YProvider, "_CLOCK", staticmethod(lambda: clock_now[0]))
        PublicMarket10YProvider._REAL_PRICES[account.ticker]["observed_at"] = (
            before_close.isoformat()
        )
        PublicMarket10YProvider._REAL_PRICES[account.ticker]["market_time"] = (
            before_close.isoformat()
        )

        async with account.sessions() as session_a, account.sessions() as session_b:
            await account.execute(first_id)(session_a)
            pid = await _backend_pid(session_b)
            task = asyncio.create_task(_run_request(session_b, account.execute(second_id)))
            try:
                await _wait_blocked_or_done(account.engine, pid, task)
                # Market closes while session_b is blocked waiting on the lock (price still fresh)
                clock_now[0] = after_close
                await session_a.commit()
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        _assert_http_error(outcome, 409)
        assert "Mercado cerrado" in str(outcome.detail)
        assert await account.order_status(first_id) == "EXECUTED"
        assert await account.order_status(second_id) == "PENDING"
        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("3")]


class TestCashMovements:
    @pytest.mark.parametrize("deposit_first", [True, False])
    async def test_deposit_and_concurrent_settlement_both_survive(
        self, account: Account, deposit_first: bool
    ) -> None:
        settlement = account.execute(await account.add_order(3))
        deposit = account.move_cash(CashDirection.DEPOSIT, Decimal("500"), "deposit-key")
        operations = (deposit, settlement) if deposit_first else (settlement, deposit)

        outcome = await _overlap(account, *operations)

        assert not isinstance(outcome, BaseException), outcome
        assert await account.cash() == _cash_after_buys(3) + 500
        assert await account.quantities() == [Decimal("3")]

    async def test_withdrawal_sees_cash_spent_by_a_concurrent_settlement(
        self, account: Account
    ) -> None:
        settlement = account.execute(await account.add_order(3))
        withdrawal = account.move_cash(CashDirection.WITHDRAW, INITIAL_CASH, "withdraw-key")

        outcome = await _overlap(account, settlement, withdrawal)

        _assert_http_error(outcome, 409)
        assert await account.cash() == _cash_after_buys(3)

    async def test_double_submit_applies_once(self, account: Account) -> None:
        deposit = account.move_cash(CashDirection.DEPOSIT, Decimal("500"), "same-key")

        outcome = await _overlap(account, deposit, deposit)

        assert not isinstance(outcome, BaseException), outcome
        assert outcome.cash_balance_ars == INITIAL_CASH + 500
        assert await account.cash() == INITIAL_CASH + 500


class TestOtherWriters:
    async def test_metadata_edit_is_visible_with_a_concurrent_settlement(
        self, account: Account
    ) -> None:
        order_id = await account.add_order(3)
        payload = PortfolioUpdate(name="Renamed Portfolio")

        await _overlap(
            account,
            lambda db: update_portfolio(account.portfolio_id, payload, account.user, db),
            account.execute(order_id),
        )

        assert await account.cash() == _cash_after_buys(3)
        async with account.sessions() as session:
            name = (
                await session.execute(
                    select(PortfolioModel.name).where(PortfolioModel.id == account.portfolio_id)
                )
            ).scalar_one()
        assert name == "Renamed Portfolio"

    async def test_metadata_edit_after_a_settlement_preserves_settled_cash(
        self, account: Account
    ) -> None:
        """Updating portfolio metadata after a concurrent settlement never overwrites cash."""
        order_id = await account.add_order(3)
        payload = PortfolioUpdate(name="Post-Settlement Name")

        outcome = await _overlap(
            account,
            account.execute(order_id),
            lambda db: update_portfolio(account.portfolio_id, payload, account.user, db),
        )

        assert outcome.name == "Post-Settlement Name"
        assert outcome.cash_balance_ars == _cash_after_buys(3)
        assert await account.cash() == _cash_after_buys(3)

    async def test_holding_edit_does_not_overwrite_a_settled_position(
        self, account: Account
    ) -> None:
        """An edit that never saw the settled position is rejected instead of replacing it."""
        order_id = await account.add_order(3)
        payload = HoldingUpsert(ticker=account.ticker, quantity=Decimal("7"))

        outcome = await _overlap(
            account,
            account.execute(order_id),
            lambda db: add_or_update_holding(account.portfolio_id, payload, account.user, db),
        )

        _assert_http_error(outcome, 409)
        assert await account.quantities() == [Decimal("3")]

    async def test_holding_delete_does_not_erase_a_concurrent_buy(self, account: Account) -> None:
        holding_id = await account.add_holding(10)
        order_id = await account.add_order(3)

        await _overlap(
            account,
            lambda db: delete_holding(account.portfolio_id, holding_id, account.user, db),
            account.execute(order_id),
        )

        assert await account.cash() == _cash_after_buys(3)
        assert await account.quantities() == [Decimal("3")]

    async def test_file_import_does_not_duplicate_a_settled_position(
        self, account: Account
    ) -> None:
        order_id = await account.add_order(3)
        content = f"ticker,quantity,average_buy_price,current_price\n{account.ticker},7,100,100\n"
        upload = UploadFile(io.BytesIO(content.encode()), filename="holdings.csv")

        outcome = await _overlap(
            account,
            account.execute(order_id),
            lambda db: upload_portfolio_file(account.portfolio_id, account.user, db, upload),
        )

        assert outcome.valid_records_count == 1
        assert await account.quantities() == [Decimal("7")]

    async def test_reconciliation_does_not_duplicate_a_settled_position(
        self, account: Account
    ) -> None:
        order_id = await account.add_order(3)
        record = CleanHoldingRecord(row_number=1, ticker=account.ticker, quantity=Decimal("7"))

        await _overlap(
            account,
            account.execute(order_id),
            lambda db: PortfolioReconciliationService().reconcile_portfolio(
                db,
                account.portfolio_id,
                [record],
                mode=ReconciliationMode.MERGE,
                user_id=account.user.id,
            ),
        )

        assert await account.quantities() == [Decimal("7")]

    async def test_execute_waits_for_a_portfolio_delete(self, account: Account) -> None:
        order_id = await account.add_order(3)

        outcome = await _overlap(
            account,
            lambda db: delete_portfolio(account.portfolio_id, account.user, db),
            account.execute(order_id),
        )

        _assert_http_error(outcome, 404)


async def test_locked_load_refreshes_state_already_in_the_session(account: Account) -> None:
    await account.add_holding(10)
    async with account.sessions() as session:
        await get_user_portfolio_or_404(account.portfolio_id, account.user, session)
        await _execute_committed(account, quantity=3)

        locked = await get_user_portfolio_or_404(
            account.portfolio_id, account.user, session, for_update=True
        )

        assert locked.cash_balance_ars == _cash_after_buys(3)
        assert [h.quantity for h in locked.holdings] == [Decimal("13")]


async def _execute_committed(account: Account, quantity: int) -> None:
    order_id = await account.add_order(quantity)
    async with account.sessions() as session:
        await _run_request(session, account.execute(order_id))
