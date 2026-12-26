"""
Integration tests for the scale and currency guarantees of both broker import paths (L-08b).

An import must keep the money the file reports: the scale check uses the quote unit of the stored
asset, an unverified position is not cleared without evidence, and an asset shared between users
never changes its currency because of one user's file.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.core.security import create_access_token, get_password_hash
from app.domain.services.market_data_provider import PublicMarket10YProvider
from app.models.asset import AssetModel
from app.models.holding import HoldingModel
from app.models.user import UserModel
from app.schemas.user import UserRole
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _isolate_market_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PublicMarket10YProvider, "_REAL_PRICES", {})
    monkeypatch.setattr(PublicMarket10YProvider, "_FX_LAST_UPDATE_AT", None)


async def _trader(session_factory: SessionFactory) -> dict[str, str]:
    user_id = uuid.uuid4()
    email = f"imp_{user_id.hex[:8]}@test.com"
    async with session_factory() as session:
        session.add(
            UserModel(
                id=user_id,
                email=email,
                hashed_password=get_password_hash("StrongPass!123", rounds=4),
                full_name="Import Trader",
                is_active=True,
                role=UserRole.TRADER,
                investor_profile="MODERATE",
            )
        )
        await session.commit()
    token = create_access_token(user_id, UserRole.TRADER, email=email)
    return {"Authorization": f"Bearer {token}"}


async def _portfolio(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    res = await client.post(
        "/api/v1/portfolios",
        headers=headers,
        json={"name": "Importación", "cash_balance_ars": "0", "cash_balance_usd": "0"},
    )
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def _seed_position(
    session_factory: SessionFactory,
    portfolio_id: str,
    ticker: str,
    *,
    asset_type: str,
    price: str,
    quantity: str = "1000",
    unverified: bool = False,
) -> None:
    async with session_factory() as session:
        session.add(
            AssetModel(
                ticker=ticker,
                name=ticker,
                asset_type=asset_type,
                currency="ARS",
                sector="OTHER",
                market="BYMA",
                price_unit=100,
            )
        )
        await session.flush()
        session.add(
            HoldingModel(
                portfolio_id=portfolio_id,
                asset_ticker=ticker,
                quantity=Decimal(quantity),
                average_buy_price=Decimal(price),
                current_price=Decimal(price),
                price_scale_unverified=unverified,
            )
        )
        await session.commit()


async def _import(
    client: httpx.AsyncClient, headers: dict[str, str], pid: str, path: str, csv: str
) -> httpx.Response:
    files = {"file": ("tenencias.csv", csv.encode(), "text/csv")}
    if path == "upload":
        return await client.post(f"/api/v1/portfolios/{pid}/upload", headers=headers, files=files)
    return await client.post(
        "/api/v1/ingestion/upload-report",
        headers=headers,
        files=files,
        data={"portfolio_id": pid},
    )


async def _holding(
    client: httpx.AsyncClient, headers: dict[str, str], pid: str, ticker: str
) -> dict[str, Any]:
    res = await client.get(f"/api/v1/portfolios/{pid}", headers=headers)
    assert res.status_code == 200, res.text
    return next(h for h in res.json()["holdings"] if h["asset_ticker"] == ticker)


@pytest.mark.parametrize("path", ["upload", "ingestion"])
@pytest.mark.parametrize("file_price", ["1500", "150000"])
async def test_untyped_row_is_scaled_with_the_stored_bond_unit(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    path: str,
    file_price: str,
) -> None:
    """A file without a type column says nothing about scale: the stored ON and the total do."""
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    await _seed_position(session_factory, pid, "PNDCO", asset_type="BOND_CORPORATE", price="140000")

    res = await _import(
        async_client,
        headers,
        pid,
        path,
        f"Ticker,Cantidad,Precio Compra,Valor Inicial,Moneda\nPNDCO,1000,{file_price},1500000,ARS\n",
    )
    assert res.status_code == 200, res.text

    holding = await _holding(async_client, headers, pid, "PNDCO")
    assert Decimal(str(holding["total_cost_native"])) == Decimal("1500000.00")


@pytest.mark.parametrize("path", ["upload", "ingestion"])
async def test_untyped_row_without_total_keeps_price_and_warns(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str
) -> None:
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    await _seed_position(
        session_factory,
        pid,
        "PNDCO",
        asset_type="BOND_CORPORATE",
        price="140000",
        unverified=True,
    )

    res = await _import(
        async_client,
        headers,
        pid,
        path,
        "Ticker,Cantidad,Precio Compra,Moneda\nPNDCO,1000,150000,ARS\n",
    )
    assert res.status_code == 200, res.text
    assert "no se pudo verificar la escala" in res.text

    holding = await _holding(async_client, headers, pid, "PNDCO")
    assert Decimal(str(holding["average_buy_price"])) == Decimal("150000")
    assert holding["scale_warning"] is not None


async def test_ingestion_without_price_keeps_the_unverified_mark(
    async_client: httpx.AsyncClient, session_factory: SessionFactory
) -> None:
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    await _seed_position(
        session_factory, pid, "TX26", asset_type="BOND_SOVEREIGN", price="12.5", unverified=True
    )

    res = await _import(
        async_client, headers, pid, "ingestion", "Ticker,Cantidad,Moneda\nTX26,2000,ARS\n"
    )
    assert res.status_code == 200, res.text

    holding = await _holding(async_client, headers, pid, "TX26")
    assert Decimal(str(holding["quantity"])) == Decimal("2000")
    assert holding["scale_warning"] is not None


@pytest.mark.parametrize("path", ["upload", "ingestion"])
async def test_verified_import_leaves_no_price_in_the_old_scale(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str
) -> None:
    """Clearing the mark must not leave a current price stored per 1 VN next to a c/100 VN cost."""
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    await _seed_position(
        session_factory, pid, "TX26", asset_type="BOND_SOVEREIGN", price="12.5", unverified=True
    )

    res = await _import(
        async_client,
        headers,
        pid,
        path,
        "Ticker,Cantidad,Precio Compra,Valor Inicial,Moneda\nTX26,1000,1250,12500,ARS\n",
    )
    assert res.status_code == 200, res.text

    holding = await _holding(async_client, headers, pid, "TX26")
    assert Decimal(str(holding["total_cost_native"])) == Decimal("12500.00")
    assert Decimal(str(holding["market_value_native"])) == Decimal("12500.00")
    assert holding["scale_warning"] is None


@pytest.mark.parametrize("path", ["upload", "ingestion"])
@pytest.mark.parametrize("ticker", ["AL30D", "GD41D"])
async def test_dollar_species_without_currency_column_is_stored_in_dollars(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str, ticker: str
) -> None:
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    res = await _import(
        async_client,
        headers,
        pid,
        path,
        f"Ticker,Cantidad,Precio Compra,Valor Inicial\n{ticker},1000,65,650\n",
    )
    assert res.status_code == 200, res.text

    holding = await _holding(async_client, headers, pid, ticker)
    assert holding["asset"]["currency"] == "USD"
    detail = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert Decimal(str(detail["subtotal_usd"])) == Decimal("650.00")
    assert Decimal(str(detail["subtotal_ars"])) == Decimal("0.00")


@pytest.mark.parametrize("path", ["upload", "ingestion"])
async def test_import_never_changes_the_currency_of_a_shared_asset(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str
) -> None:
    """One user's dollar file must not revalue the peso position of another user."""
    owner = await _trader(session_factory)
    owner_pid = await _portfolio(async_client, owner)
    res = await _import(
        async_client,
        owner,
        owner_pid,
        path,
        "Ticker,Cantidad,Precio Compra,Moneda\nAAPL,10,20000,ARS\n",
    )
    assert res.status_code == 200, res.text

    other = await _trader(session_factory)
    other_pid = await _portfolio(async_client, other)
    for quantity in ("5", "6"):  # the second file updates the position the first one added
        await _import(
            async_client,
            other,
            other_pid,
            path,
            f"Ticker,Cantidad,Precio Compra,Moneda\nAAPL,{quantity},12,USD\n",
        )

    holding = await _holding(async_client, owner, owner_pid, "AAPL")
    assert holding["asset"]["currency"] == "ARS"
    detail = (await async_client.get(f"/api/v1/portfolios/{owner_pid}", headers=owner)).json()
    assert Decimal(str(detail["subtotal_ars"])) == Decimal("200000.00")
    assert Decimal(str(detail["subtotal_usd"])) == Decimal("0.00")


@pytest.mark.parametrize("path", ["upload", "ingestion"])
async def test_only_holder_can_correct_the_currency_and_no_old_price_remains(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str
) -> None:
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    for price, currency in (("20000", "ARS"), ("12", "USD")):
        res = await _import(
            async_client,
            headers,
            pid,
            path,
            f"Ticker,Cantidad,Precio Compra,Moneda\nAAPL,10,{price},{currency}\n",
        )
        assert res.status_code == 200, res.text

    detail = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert Decimal(str(detail["subtotal_usd"])) == Decimal("120.00")
    assert Decimal(str(detail["subtotal_ars"])) == Decimal("0.00")


@pytest.mark.parametrize("path", ["upload", "ingestion"])
async def test_file_without_currency_keeps_the_stored_one(
    async_client: httpx.AsyncClient, session_factory: SessionFactory, path: str
) -> None:
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    for csv in (
        "Ticker,Cantidad,Precio Compra,Moneda\nAAPL,10,12,USD\n",
        "Ticker,Cantidad,Precio Compra\nAAPL,20,13\n",
    ):
        assert (await _import(async_client, headers, pid, path, csv)).status_code == 200

    detail = (await async_client.get(f"/api/v1/portfolios/{pid}", headers=headers)).json()
    assert detail["holdings"][0]["asset"]["currency"] == "USD"
    assert Decimal(str(detail["holdings"][0]["total_cost_native"])) == Decimal("260.00")
    assert Decimal(str(detail["subtotal_ars"])) == Decimal("0.00")


@pytest.mark.parametrize(
    ("row", "expected_cost", "expected_price"),
    [
        ("Ticker,Cantidad,Moneda\nPNDCO,500,ARS\n", "140000", "140000"),
        ("Ticker,Cantidad,Valor Actual,Moneda\nPNDCO,500,700000,ARS\n", "140000", "140000"),
        ("Ticker,Cantidad,Precio Actual,Moneda\nPNDCO,500,150000,ARS\n", "140000", "150000"),
        ("Ticker,Cantidad,Precio Compra,Moneda\nPNDCO,500,130000,ARS\n", "130000", "140000"),
    ],
)
async def test_upload_only_replaces_the_prices_the_file_reports(
    async_client: httpx.AsyncClient,
    session_factory: SessionFactory,
    row: str,
    expected_cost: str,
    expected_price: str,
) -> None:
    """A missing price column must never reset the stored cost or price to zero (L-08c)."""
    headers = await _trader(session_factory)
    pid = await _portfolio(async_client, headers)
    await _seed_position(session_factory, pid, "PNDCO", asset_type="BOND_CORPORATE", price="140000")

    res = await _import(async_client, headers, pid, "upload", row)
    assert res.status_code == 200, res.text

    holding = await _holding(async_client, headers, pid, "PNDCO")
    assert Decimal(str(holding["quantity"])) == Decimal("500")
    assert Decimal(str(holding["average_buy_price"])) == Decimal(expected_cost)
    assert Decimal(str(holding["current_price"])) == Decimal(expected_price)
