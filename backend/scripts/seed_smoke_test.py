"""
Script Semilla de Demostración de Alta Velocidad para InvestAI Enterprise.
Crea o actualiza el usuario demo, catálogo BYMA calibrado y cartera institucional en < 0.3s.
"""

import asyncio
import logging
import os
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

# Asegurar backend en sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import AsyncSessionLocal, async_engine, init_db
from app.core.security import get_password_hash
from app.domain.services.cedear_catalog import CEDEAR_SPECS
from app.domain.services.market_data_provider import infer_instrument_metadata
from app.domain.services.session_manager import MultiCalendarSessionManager
from app.models import AssetModel, HoldingModel, PortfolioModel, UserModel
from app.schemas.user import UserRole
from app.services.portfolio_service import retail_portfolio_scope

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s")
logger = logging.getLogger("investai.seed")

DEMO_EMAIL = "demo@investai.com"
DEMO_PASSWORD = "InvestAI2026!"
DEMO_PORTFOLIO_NAME = "Cartera Institucional Alfa"

DEMO_ASSETS = [
    {
        "ticker": "GGAL",
        "name": "Grupo Financiero Galicia S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "FINANCIAL_SERVICES",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "YPFD",
        "name": "YPF S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "ENERGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "PAMP",
        "name": "Pampa Energía S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "ENERGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "BMA",
        "name": "Banco Macro S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "FINANCIAL_SERVICES",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "ALUA",
        "name": "Aluar Aluminio Argentino S.A.I.C.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "BASIC_MATERIALS",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "TXAR",
        "name": "Ternium Argentina S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "BASIC_MATERIALS",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "COME",
        "name": "Sociedad Comercial del Plata S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "INDUSTRIALS",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "CEPU",
        "name": "Central Puerto S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "UTILITIES",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "EDN",
        "name": "Edenor S.A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "UTILITIES",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "CRES",
        "name": "Cresud S.A.C.I.F. y A.",
        "asset_type": "EQUITY",
        "currency": "ARS",
        "sector": "REAL_ESTATE",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "AAPL",
        "name": f"Apple Inc. (CEDEAR {int(CEDEAR_SPECS['AAPL'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["AAPL"].ratio,
        "underlying_ticker": CEDEAR_SPECS["AAPL"].underlying_ticker,
    },
    {
        "ticker": "NVDA",
        "name": f"NVIDIA Corp. (CEDEAR {int(CEDEAR_SPECS['NVDA'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["NVDA"].ratio,
        "underlying_ticker": CEDEAR_SPECS["NVDA"].underlying_ticker,
    },
    {
        "ticker": "MSFT",
        "name": f"Microsoft Corp. (CEDEAR {int(CEDEAR_SPECS['MSFT'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["MSFT"].ratio,
        "underlying_ticker": CEDEAR_SPECS["MSFT"].underlying_ticker,
    },
    {
        "ticker": "SPY",
        "name": f"SPDR S&P 500 ETF Trust (CEDEAR {int(CEDEAR_SPECS['SPY'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "INDEX_ETF",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["SPY"].ratio,
        "underlying_ticker": CEDEAR_SPECS["SPY"].underlying_ticker,
    },
    {
        "ticker": "QQQ",
        "name": f"Invesco QQQ Trust (CEDEAR {int(CEDEAR_SPECS['QQQ'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "INDEX_ETF",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["QQQ"].ratio,
        "underlying_ticker": CEDEAR_SPECS["QQQ"].underlying_ticker,
    },
    {
        "ticker": "MELI",
        "name": f"MercadoLibre Inc. (CEDEAR {int(CEDEAR_SPECS['MELI'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER_CYCLICAL",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["MELI"].ratio,
        "underlying_ticker": CEDEAR_SPECS["MELI"].underlying_ticker,
    },
    {
        "ticker": "KO",
        "name": f"The Coca-Cola Co. (CEDEAR {int(CEDEAR_SPECS['KO'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER_DEFENSIVE",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["KO"].ratio,
        "underlying_ticker": CEDEAR_SPECS["KO"].underlying_ticker,
    },
    {
        "ticker": "TSLA",
        "name": f"Tesla Inc. (CEDEAR {int(CEDEAR_SPECS['TSLA'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "CONSUMER_CYCLICAL",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["TSLA"].ratio,
        "underlying_ticker": CEDEAR_SPECS["TSLA"].underlying_ticker,
    },
    {
        "ticker": "AMZN",
        "name": f"Amazon.com Inc. (CEDEAR {int(CEDEAR_SPECS['AMZN'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["AMZN"].ratio,
        "underlying_ticker": CEDEAR_SPECS["AMZN"].underlying_ticker,
    },
    {
        "ticker": "GOOGL",
        "name": f"Alphabet Inc. (CEDEAR {int(CEDEAR_SPECS['GOOGL'].ratio)}:1)",
        "asset_type": "CEDEAR",
        "currency": "ARS",
        "sector": "TECHNOLOGY",
        "market": "BYMA",
        "price_unit": 1,
        "cedear_ratio": CEDEAR_SPECS["GOOGL"].ratio,
        "underlying_ticker": CEDEAR_SPECS["GOOGL"].underlying_ticker,
    },
    {
        "ticker": "AL30",
        "name": "Bono Rep. Argentina USD Step-Up 2030 (ARS)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "ARS",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "AL30D",
        "name": "Bono Rep. Argentina USD Step-Up 2030 (USD MEP)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "USD",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "GD30",
        "name": "Bono Global Rep. Argentina USD 2030 (ARS)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "ARS",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "GD30D",
        "name": "Bono Global Rep. Argentina USD 2030 (USD MEP)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "USD",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "AE38",
        "name": "Bono Rep. Argentina USD 2038 (ARS)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "ARS",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
    {
        "ticker": "AE38D",
        "name": "Bono Rep. Argentina USD 2038 (USD MEP)",
        "asset_type": "BOND_SOVEREIGN",
        "currency": "USD",
        "sector": "GOVERNMENT",
        "market": "BYMA",
        "price_unit": 100,
        "cedear_ratio": None,
        "underlying_ticker": None,
    },
]

DEMO_HOLDINGS = [
    {
        "asset_ticker": "GGAL",
        "quantity": Decimal("1500"),
        "average_buy_price": Decimal("4850"),
        "current_price": Decimal("4980"),
    },
    {
        "asset_ticker": "YPFD",
        "quantity": Decimal("250"),
        "average_buy_price": Decimal("28500"),
        "current_price": Decimal("29850"),
    },
    {
        "asset_ticker": "AAPL",
        "quantity": Decimal("180"),
        "average_buy_price": Decimal("14200"),
        "current_price": Decimal("15120"),
    },
    {
        "asset_ticker": "AL30",
        "quantity": Decimal("5000"),
        "average_buy_price": Decimal("79000"),
        "current_price": Decimal("83870"),
    },
]


async def seed_demo_data() -> None:
    await init_db()

    async with AsyncSessionLocal() as session:
        # 1. Asegurar Activos en BYMA en una sola consulta en lote con métricas 10Y
        existing_assets_res = await session.execute(select(AssetModel))
        existing_assets_map = {a.ticker: a for a in existing_assets_res.scalars().all()}

        session_mgr = MultiCalendarSessionManager()
        new_count = 0
        for asset_data in DEMO_ASSETS:
            t_sym = asset_data["ticker"]
            meta = infer_instrument_metadata(t_sym)
            resolved_calendar = session_mgr.resolve_calendar(
                ticker=t_sym,
                asset_type=asset_data["asset_type"],
                market=asset_data["market"],
            ).calendar.value
            if t_sym not in existing_assets_map:
                asset_obj = AssetModel(**asset_data, market_calendar=resolved_calendar)
                session.add(asset_obj)
                new_count += 1
            else:
                asset_obj = existing_assets_map[t_sym]
                asset_obj.market_calendar = resolved_calendar

            asset_obj.history_start_date = meta.get("history_start_date", "2016-11-01")
            asset_obj.history_years_available = float(meta.get("history_years_available", 10.0))
            asset_obj.data_points_count = int(meta.get("data_points_count", 2520))
            asset_obj.cagr_annualized = float(meta.get("cagr_annualized", 0.14))
            asset_obj.volatility_annualized = float(meta.get("volatility_annualized", 0.25))
            asset_obj.sharpe_ratio = float(meta.get("sharpe_ratio", 0.48))
            asset_obj.sortino_ratio = float(meta.get("sortino_ratio", 0.68))
            asset_obj.max_drawdown = float(meta.get("max_drawdown", 0.28))
            asset_obj.beta_market = float(meta.get("beta_market", 1.0))
            asset_obj.var_95_daily = float(meta.get("var_95_daily", 0.026))
            asset_obj.pe_ratio = meta.get("pe_ratio")
            asset_obj.pb_ratio = meta.get("pb_ratio")
            asset_obj.roe_pct = meta.get("roe_pct")
            asset_obj.debt_to_equity = meta.get("debt_to_equity")
            asset_obj.dividend_yield_pct = meta.get("dividend_yield_pct")
            asset_obj.market_cap_usd = meta.get("market_cap_usd")
            asset_obj.ytm_tir_pct = meta.get("ytm_tir_pct")
            asset_obj.modified_duration = meta.get("modified_duration")
            asset_obj.parity_pct = meta.get("parity_pct")
            asset_obj.metrics_payload = meta
            asset_obj.price_observed_at = None

        await session.commit()
        if new_count:
            logger.info(f"Insertados {new_count} activos BYMA con métricas 10Y en catálogo.")

        # 2. Asegurar Usuario Demo (evita re-hashear bcrypt si ya existe)
        stmt = select(UserModel).where(UserModel.email == DEMO_EMAIL)
        result = await session.execute(stmt)
        user = result.scalar_one_or_none()

        if not user:
            logger.info(f"Creando usuario demo: {DEMO_EMAIL} con rol TRADER...")
            user = UserModel(
                id=str(uuid.uuid4()),
                email=DEMO_EMAIL,
                hashed_password=get_password_hash(DEMO_PASSWORD),
                full_name="Trader Demo InvestAI",
                is_active=True,
                role=UserRole.TRADER.value,
                investor_profile="MODERATE",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
        else:
            # Asegurar rol TRADER activo
            if user.role != UserRole.TRADER.value and user.role != UserRole.ADMIN.value:
                user.role = UserRole.TRADER.value
                await session.commit()

        user_id_str = str(user.id)

        # 3. Asegurar Cartera Institucional Demo
        stmt = select(PortfolioModel).where(
            PortfolioModel.user_id == user_id_str,
            PortfolioModel.name == DEMO_PORTFOLIO_NAME,
            retail_portfolio_scope(),
        )
        result = await session.execute(stmt)
        portfolio = result.scalar_one_or_none()

        if not portfolio:
            portfolio = PortfolioModel(
                id=str(uuid.uuid4()),
                user_id=user_id_str,
                name=DEMO_PORTFOLIO_NAME,
                investor_profile="MODERATE",
                cash_balance_ars=Decimal("2500000"),
                cash_balance_usd=Decimal("15000"),
                updated_at=datetime.now(UTC),
            )
            session.add(portfolio)
            await session.commit()
            await session.refresh(portfolio)

        portfolio_id_str = str(portfolio.id)

        # 4. Asegurar Tenencias / Posiciones Calibradas en lote
        holdings_res = await session.execute(
            select(HoldingModel).where(HoldingModel.portfolio_id == portfolio_id_str)
        )
        existing_holdings_map = {h.asset_ticker: h for h in holdings_res.scalars().all()}

        for holding_data in DEMO_HOLDINGS:
            ticker = holding_data["asset_ticker"]
            if ticker not in existing_holdings_map:
                session.add(
                    HoldingModel(
                        portfolio_id=portfolio_id_str,
                        asset_ticker=ticker,
                        quantity=holding_data["quantity"],
                        average_buy_price=holding_data["average_buy_price"],
                        current_price=holding_data["current_price"],
                        price_observed_at=None,
                    )
                )
            else:
                # Calibrar precio actual de mercado si quedó con valor viejo
                existing_h = existing_holdings_map[ticker]
                existing_h.current_price = holding_data["current_price"]
                existing_h.price_observed_at = None
                if ticker == "AL30" and existing_h.average_buy_price < Decimal("700"):
                    existing_h.average_buy_price = holding_data["average_buy_price"]

        await session.commit()

    await async_engine.dispose()
    logger.info("Semilla institucional verificada y calibrada.")


if __name__ == "__main__":
    asyncio.run(seed_demo_data())
