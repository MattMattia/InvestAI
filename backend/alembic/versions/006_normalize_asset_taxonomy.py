"""006_normalize_asset_taxonomy

Revision ID: 006_normalize_asset_taxonomy
Revises: 005_order_type_and_price_unit
Create Date: 2026-12-23 19:55:00.000000

DML data migration for L-08b (uses frozen copies of lists and patterns, zero app.* imports):
1. Corrects assets.asset_type by ticker (Rules 1 & 2) before touching price_unit; normalizes
   remaining stored asset_type values; fixed-income rows without ticker evidence become UNKNOWN.
2. Normalizes assets.sector and sets price_unit = 100 on fixed-income assets (1 otherwise).
3. Sets currency = 'USD' on D species of ARS_USD_SOVEREIGNS; switches unheld GD35 USD -> ARS.
4. Converts ARS_USD_SOVEREIGNS holdings denominated in ARS with prices in (0, 2000) to c/100 VN
   (ROUND(x * 100, 8)), keeping quantity and cash balances strictly untouched.
5. Strips reference_price and current_price from assets.metrics_payload on fixed-income assets.
6. Flags holdings.price_scale_unverified = true on non-sovereign/peso fixed-income holdings
   with price_unit = 100 and positive prices.
7. Cancels all active (non-terminal) rebalance_orders with the system scale-update reason.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import context, op

logger = logging.getLogger("alembic.migration.006")

revision: str = "006_normalize_asset_taxonomy"
down_revision: str | None = "005_order_type_and_price_unit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT: str = "5s"

# Threshold valid for hard-dollar sovereign bonds in ARS at current price/CCL levels.
# Decides exclusively on ARS_USD_SOVEREIGNS denominated in ARS.
_SOVEREIGN_SCALE_THRESHOLD: Decimal = Decimal("2000")

_ARS_USD_SOVEREIGNS: tuple[str, ...] = (
    "AL29",
    "AL30",
    "AL35",
    "AL41",
    "AE38",
    "GD29",
    "GD30",
    "GD35",
    "GD38",
    "GD41",
    "GD46",
)
_ARS_USD_SOVEREIGN_D_SPECIES: tuple[str, ...] = tuple(f"{t}D" for t in _ARS_USD_SOVEREIGNS)
_ARS_USD_SOVEREIGNS_SET: frozenset[str] = frozenset(_ARS_USD_SOVEREIGNS)
_ARS_USD_SOVEREIGN_D_SET: frozenset[str] = frozenset(_ARS_USD_SOVEREIGN_D_SPECIES)

_CATALOG_ASSET_TYPES: dict[str, str] = {
    "GGAL": "EQUITY",
    "YPFD": "EQUITY",
    "PAMP": "EQUITY",
    "BMA": "EQUITY",
    "ALUA": "EQUITY",
    "TXAR": "EQUITY",
    "CRES": "EQUITY",
    "CEPU": "EQUITY",
    "EDN": "EQUITY",
    "COME": "EQUITY",
    "AAPL": "CEDEAR",
    "MSFT": "CEDEAR",
    "NVDA": "CEDEAR",
    "GOOGL": "CEDEAR",
    "AMZN": "CEDEAR",
    "MELI": "CEDEAR",
    "TSLA": "CEDEAR",
    "KO": "CEDEAR",
    "SPY": "CEDEAR",
    "QQQ": "CEDEAR",
    "VISTA": "CEDEAR",
    "AL30": "BOND_SOVEREIGN",
    "AL30D": "BOND_SOVEREIGN",
    "GD30": "BOND_SOVEREIGN",
    "GD30D": "BOND_SOVEREIGN",
    "AE38": "BOND_SOVEREIGN",
    "AE38D": "BOND_SOVEREIGN",
    "GD35": "BOND_SOVEREIGN",
}

_KNOWN_LOCAL_EQUITIES: frozenset[str] = frozenset(
    {
        "GGAL",
        "YPFD",
        "PAMP",
        "BMA",
        "BBAR",
        "ALUA",
        "TXAR",
        "CRES",
        "TGSU2",
        "TECO2",
        "CEPU",
        "EDN",
        "TRAN",
        "LOMA",
        "MIRG",
        "COME",
        "BYMA",
        "VALO",
        "SUPV",
        "MORI",
        "BHIP",
        "BPAT",
        "DGCU2",
        "CGPA2",
        "BOLT",
        "AUSO",
        "OEST",
        "INVJ",
        "HAVA",
        "SEMI",
        "MOLI",
        "AGRO",
    }
)

_KNOWN_CEDEAR_TICKERS: frozenset[str] = frozenset(
    {
        "AAPL",
        "NVDA",
        "MSFT",
        "GOOGL",
        "GOOG",
        "AMZN",
        "META",
        "TSLA",
        "SPY",
        "QQQ",
        "MELI",
        "KO",
        "WMT",
        "JPM",
        "BRKB",
        "XOM",
        "VISTA",
        "VIST",
        "BABA",
        "AMD",
        "INTC",
        "NFLX",
        "DIS",
        "GOLD",
        "VALE",
        "PBR",
        "NU",
        "GLOB",
        "DESP",
        "BIOX",
        "PEP",
        "PG",
        "JNJ",
        "MCD",
        "NKE",
        "UNH",
        "V",
        "MA",
        "PYPL",
        "CRM",
        "ORCL",
        "IBM",
        "CSCO",
        "QCOM",
        "AVGO",
        "TXN",
        "ADBE",
        "UBER",
        "ABNB",
        "SHOP",
        "SQ",
        "COIN",
        "ARKK",
        "IWM",
        "DIA",
        "EWZ",
        "XLE",
        "XLF",
    }
)

# Frozen prefixes from KNOWN_BOND_PREFIXES excluding 2-character prefixes (S1..S3, T1..T2)
_SAFE_BOND_PREFIXES: tuple[str, ...] = (
    "AL29",
    "AL30",
    "AL35",
    "AE38",
    "AL41",
    "GD29",
    "GD30",
    "GD35",
    "GD38",
    "GD41",
    "GD46",
    "TX26",
    "TX28",
    "TZX",
    "TZP",
    "DICP",
    "PARP",
    "CUAP",
    "PR13",
    "BOPREAL",
    "BP26",
    "BPY26",
    "BPOA",
    "BPOB",
    "BPOC",
    "BPOD",
    "LECAP",
    "BONCAP",
)
_TREASURY_PREFIXES: frozenset[str] = frozenset({"LECAP", "BONCAP"})

_RE_SOVEREIGN = re.compile(r"^(?:AL|GD|AE|TX|TV|TO)\d{2}")
_RE_TREASURY_BILL = re.compile(r"^[ST]\d{2}[A-Z]\d")
_RE_T2X = re.compile(r"^T2X\d")
_RE_CORPORATE_ON = re.compile(r"^(?:YMC|IRC|TLC|MTC)")

_FIXED_INCOME_TYPES: frozenset[str] = frozenset(
    {"BOND_SOVEREIGN", "BOND_CORPORATE", "TREASURY_BILL"}
)

_ASSET_TYPE_MAP: dict[str, str] = {
    "STOCK": "EQUITY",
    "EQUITY": "EQUITY",
    "ACCION": "EQUITY",
    "CEDEAR": "CEDEAR",
    "BOND": "BOND_SOVEREIGN",
    "BOND_SOVEREIGN": "BOND_SOVEREIGN",
    "SOVEREIGN_BOND": "BOND_SOVEREIGN",
    "BONO": "BOND_SOVEREIGN",
    "BOND_CORPORATE": "BOND_CORPORATE",
    "CORPORATE_BOND": "BOND_CORPORATE",
    "ON": "BOND_CORPORATE",
    "TREASURY_BILL": "TREASURY_BILL",
    "LETRA": "TREASURY_BILL",
    "LECAP": "TREASURY_BILL",
    "BONCAP": "TREASURY_BILL",
    "CASH": "CASH",
    "UNKNOWN": "UNKNOWN",
}

_SECTOR_MAP: dict[str, str] = {
    "FINANCIALS": "FINANCIAL_SERVICES",
    "FINANCIAL_SERVICES": "FINANCIAL_SERVICES",
    "MATERIALS": "BASIC_MATERIALS",
    "BASIC_MATERIALS": "BASIC_MATERIALS",
    "REAL ESTATE & AGRO": "REAL_ESTATE",
    "REAL_ESTATE": "REAL_ESTATE",
    "CONGLOMERATES": "INDUSTRIALS",
    "INDUSTRIALS": "INDUSTRIALS",
    "CONSUMER": "CONSUMER_DEFENSIVE",
    "CONSUMER STAPLES": "CONSUMER_DEFENSIVE",
    "CONSUMER_DEFENSIVE": "CONSUMER_DEFENSIVE",
    "CONSUMER DISCRETIONARY": "CONSUMER_CYCLICAL",
    "AUTOMOTIVE": "CONSUMER_CYCLICAL",
    "CONSUMER_CYCLICAL": "CONSUMER_CYCLICAL",
    "SOVEREIGN": "GOVERNMENT",
    "SOVEREIGN_BOND": "GOVERNMENT",
    "GOVERNMENT": "GOVERNMENT",
    "INDEX ETF": "INDEX_ETF",
    "INDEX_ETF": "INDEX_ETF",
    "TECHNOLOGY": "TECHNOLOGY",
    "ENERGY": "ENERGY",
    "HEALTHCARE": "HEALTHCARE",
    "UTILITIES": "UTILITIES",
    "COMMUNICATION_SERVICES": "COMMUNICATION_SERVICES",
    "CASH_EQUIVALENT": "CASH_EQUIVALENT",
    "OTHER": "OTHER",
}

_TERMINAL_STATUSES_SQL: str = "('EXECUTED', 'FILLED', 'CANCELLED', 'REJECTED', 'FAILED')"
_CANCEL_REASON_SUFFIX: str = (
    " | Cancelada: actualización de precios del sistema. Vuelva a cargarla si corresponde."
)


def _sql_in_list(values: Sequence[str]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _begin_pg_guard() -> str | None:
    if op.get_context().dialect.name != "postgresql":
        return None
    previous = None
    if not context.is_offline_mode():
        previous = (
            op.get_bind().execute(sa.text("SELECT current_setting('lock_timeout')")).scalar_one()
        )
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    return previous


def _end_pg_guard(previous: str | None) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    if previous is None:
        op.execute("RESET lock_timeout")
        return
    op.get_bind().execute(
        sa.text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous}
    )


def _classify_asset_type_rules_1_2(ticker: str) -> str | None:
    t = (ticker or "").strip().upper()
    if t in _CATALOG_ASSET_TYPES:
        return _CATALOG_ASSET_TYPES[t]
    if t in _KNOWN_LOCAL_EQUITIES:
        return "EQUITY"
    if t in _KNOWN_CEDEAR_TICKERS:
        return "CEDEAR"
    if _RE_SOVEREIGN.match(t) or _RE_T2X.match(t):
        return "BOND_SOVEREIGN"
    if _RE_TREASURY_BILL.match(t):
        return "TREASURY_BILL"
    if _RE_CORPORATE_ON.match(t):
        return "BOND_CORPORATE"
    for pref in _SAFE_BOND_PREFIXES:
        if t.startswith(pref):
            return "TREASURY_BILL" if pref in _TREASURY_PREFIXES else "BOND_SOVEREIGN"
    return None


def _resolve_asset_type(ticker: str, stored_type: str | None) -> str:
    """Apply Rules 1 & 2 first; fixed-income without ticker evidence becomes UNKNOWN."""
    by_ticker = _classify_asset_type_rules_1_2(ticker)
    if by_ticker is not None:
        return by_ticker
    key = " ".join(str(stored_type or "").strip().upper().split())
    normalized = _ASSET_TYPE_MAP.get(key, "UNKNOWN")
    if normalized in _FIXED_INCOME_TYPES:
        return "UNKNOWN"
    return normalized


def _normalize_sector(stored_sector: str | None) -> str:
    key = " ".join(str(stored_sector or "").strip().upper().split())
    if key in _SECTOR_MAP:
        return _SECTOR_MAP[key]
    return _SECTOR_MAP.get(key.replace(" ", "_"), "OTHER")


def _downgrade_guard_do_block() -> str:
    return "\n".join(
        [
            "DO $$",
            "DECLARE",
            "    n_blocked bigint;",
            "BEGIN",
            "    SELECT count(*) INTO n_blocked FROM rebalance_orders o",
            f"    WHERE UPPER(o.status) NOT IN {_TERMINAL_STATUSES_SQL}",
            "      AND (",
            "          UPPER(o.order_type) = 'LIMIT'",
            "          OR EXISTS (",
            "              SELECT 1 FROM assets a",
            "              WHERE UPPER(a.ticker) = UPPER(o.ticker) AND a.price_unit = 100",
            "          )",
            "      );",
            "    IF n_blocked > 0 THEN",
            "        RAISE EXCEPTION 'Downgrade abort (006): % active LIMIT or price_unit=100 order(s) exist. "
            "Cancel those orders before downgrading.', n_blocked;",
            "    END IF;",
            "END",
            "$$;",
        ]
    )


def _assert_downgrade_safe(conn: sa.Connection) -> None:
    n_blocked = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM rebalance_orders o "
                f"WHERE UPPER(o.status) NOT IN {_TERMINAL_STATUSES_SQL} "
                "AND ("
                "    UPPER(o.order_type) = 'LIMIT' "
                "    OR EXISTS ("
                "        SELECT 1 FROM assets a "
                "        WHERE UPPER(a.ticker) = UPPER(o.ticker) AND a.price_unit = 100"
                "    )"
                ")"
            )
        ).scalar_one()
    )
    if n_blocked > 0:
        raise RuntimeError(
            f"Downgrade abort (006): {n_blocked} active LIMIT or price_unit=100 order(s) exist. "
            "Cancel those orders before downgrading."
        )


def _upgrade_offline_postgresql() -> None:
    sovereigns_sql = _sql_in_list(_ARS_USD_SOVEREIGNS)
    d_species_sql = _sql_in_list(_ARS_USD_SOVEREIGN_D_SPECIES)
    equities_sql = _sql_in_list(
        sorted(_KNOWN_LOCAL_EQUITIES | {k for k, v in _CATALOG_ASSET_TYPES.items() if v == "EQUITY"})
    )
    cedears_sql = _sql_in_list(
        sorted(_KNOWN_CEDEAR_TICKERS | {k for k, v in _CATALOG_ASSET_TYPES.items() if v == "CEDEAR"})
    )
    sov_prefixes_re = "^(" + "|".join(p for p in _SAFE_BOND_PREFIXES if p not in _TREASURY_PREFIXES) + ")"
    tb_prefixes_re = "^(" + "|".join(sorted(_TREASURY_PREFIXES)) + ")"
    threshold = int(_SOVEREIGN_SCALE_THRESHOLD)

    # 1. Reclassify asset_type by Rules 1 & 2, then normalize remaining (unknown for unsupported FI)
    op.execute(
        f"""
        UPDATE assets
        SET asset_type = CASE
            WHEN UPPER(ticker) IN {equities_sql} THEN 'EQUITY'
            WHEN UPPER(ticker) IN {cedears_sql} THEN 'CEDEAR'
            WHEN UPPER(ticker) ~ '^(AL|GD|AE|TX|TV|TO)[0-9]{{2}}'
                 OR UPPER(ticker) ~ '^T2X[0-9]'
                 OR UPPER(ticker) ~ '{sov_prefixes_re}' THEN 'BOND_SOVEREIGN'
            WHEN UPPER(ticker) ~ '^[ST][0-9]{{2}}[A-Z][0-9]'
                 OR UPPER(ticker) ~ '{tb_prefixes_re}' THEN 'TREASURY_BILL'
            WHEN UPPER(ticker) ~ '^(YMC|IRC|TLC|MTC)' THEN 'BOND_CORPORATE'
            WHEN UPPER(TRIM(asset_type)) IN ('STOCK', 'EQUITY', 'ACCION') THEN 'EQUITY'
            WHEN UPPER(TRIM(asset_type)) = 'CEDEAR' THEN 'CEDEAR'
            WHEN UPPER(TRIM(asset_type)) = 'CASH' THEN 'CASH'
            ELSE 'UNKNOWN'
        END
        """
    )

    # 2. Normalize sector and set price_unit
    op.execute(
        """
        UPDATE assets
        SET sector = CASE UPPER(TRIM(sector))
                WHEN 'FINANCIALS' THEN 'FINANCIAL_SERVICES'
                WHEN 'FINANCIAL_SERVICES' THEN 'FINANCIAL_SERVICES'
                WHEN 'MATERIALS' THEN 'BASIC_MATERIALS'
                WHEN 'BASIC_MATERIALS' THEN 'BASIC_MATERIALS'
                WHEN 'REAL ESTATE & AGRO' THEN 'REAL_ESTATE'
                WHEN 'REAL_ESTATE' THEN 'REAL_ESTATE'
                WHEN 'CONGLOMERATES' THEN 'INDUSTRIALS'
                WHEN 'INDUSTRIALS' THEN 'INDUSTRIALS'
                WHEN 'CONSUMER' THEN 'CONSUMER_DEFENSIVE'
                WHEN 'CONSUMER STAPLES' THEN 'CONSUMER_DEFENSIVE'
                WHEN 'CONSUMER_DEFENSIVE' THEN 'CONSUMER_DEFENSIVE'
                WHEN 'CONSUMER DISCRETIONARY' THEN 'CONSUMER_CYCLICAL'
                WHEN 'AUTOMOTIVE' THEN 'CONSUMER_CYCLICAL'
                WHEN 'CONSUMER_CYCLICAL' THEN 'CONSUMER_CYCLICAL'
                WHEN 'SOVEREIGN' THEN 'GOVERNMENT'
                WHEN 'SOVEREIGN_BOND' THEN 'GOVERNMENT'
                WHEN 'GOVERNMENT' THEN 'GOVERNMENT'
                WHEN 'INDEX ETF' THEN 'INDEX_ETF'
                WHEN 'INDEX_ETF' THEN 'INDEX_ETF'
                WHEN 'TECHNOLOGY' THEN 'TECHNOLOGY'
                WHEN 'ENERGY' THEN 'ENERGY'
                WHEN 'HEALTHCARE' THEN 'HEALTHCARE'
                WHEN 'UTILITIES' THEN 'UTILITIES'
                WHEN 'COMMUNICATION_SERVICES' THEN 'COMMUNICATION_SERVICES'
                WHEN 'CASH_EQUIVALENT' THEN 'CASH_EQUIVALENT'
                ELSE 'OTHER'
            END,
            price_unit = CASE
                WHEN asset_type IN ('BOND_SOVEREIGN', 'BOND_CORPORATE', 'TREASURY_BILL') THEN 100
                ELSE 1
            END
        """
    )

    # 3. Currency fixes
    op.execute(f"UPDATE assets SET currency = 'USD' WHERE UPPER(ticker) IN {d_species_sql}")
    op.execute(
        """
        UPDATE assets
        SET currency = 'ARS'
        WHERE UPPER(ticker) = 'GD35'
          AND UPPER(currency) = 'USD'
          AND NOT EXISTS (SELECT 1 FROM holdings WHERE UPPER(asset_ticker) = 'GD35')
        """
    )

    # 4. Scale conversion for ARS_USD_SOVEREIGNS in ARS
    op.execute(
        f"""
        UPDATE holdings
        SET average_buy_price = CASE
                WHEN average_buy_price > 0 AND average_buy_price < {threshold}
                THEN ROUND(average_buy_price * 100, 8)
                ELSE average_buy_price
            END,
            current_price = CASE
                WHEN current_price > 0 AND current_price < {threshold}
                THEN ROUND(current_price * 100, 8)
                ELSE current_price
            END
        WHERE asset_ticker IN (
            SELECT ticker FROM assets
            WHERE UPPER(ticker) IN {sovereigns_sql} AND UPPER(currency) = 'ARS'
        )
        """
    )

    # 5. Strip reference_price and current_price from metrics_payload on fixed income
    op.execute(
        """
        UPDATE assets
        SET metrics_payload = (metrics_payload::jsonb - 'reference_price' - 'current_price')::json
        WHERE asset_type IN ('BOND_SOVEREIGN', 'BOND_CORPORATE', 'TREASURY_BILL')
          AND metrics_payload IS NOT NULL
          AND jsonb_typeof(metrics_payload::jsonb) = 'object'
        """
    )

    # 6. Flag price_scale_unverified for non-sovereign/peso fixed income with positive prices
    exempt_sql = _sql_in_list(_ARS_USD_SOVEREIGNS + _ARS_USD_SOVEREIGN_D_SPECIES)
    op.execute(
        f"""
        UPDATE holdings
        SET price_scale_unverified = true
        WHERE (average_buy_price > 0 OR current_price > 0)
          AND asset_ticker IN (
              SELECT ticker FROM assets
              WHERE price_unit = 100 AND UPPER(ticker) NOT IN {exempt_sql}
          )
        """
    )

    # 7. Cancel active orders
    escaped_suffix = _CANCEL_REASON_SUFFIX.replace("'", "''")
    op.execute(
        f"""
        UPDATE rebalance_orders
        SET status = 'CANCELLED',
            justification = COALESCE(justification, '') || '{escaped_suffix}'
        WHERE UPPER(status) NOT IN {_TERMINAL_STATUSES_SQL}
        """
    )


def _upgrade_online(conn: sa.Connection) -> None:
    is_pg = conn.dialect.name == "postgresql"
    threshold = int(_SOVEREIGN_SCALE_THRESHOLD)

    # 1, 2, 3, 5: Assets taxonomy, sector, price_unit, currency, metrics_payload
    held_tickers = {
        str(row[0]).strip().upper()
        for row in conn.execute(sa.text("SELECT DISTINCT asset_ticker FROM holdings")).fetchall()
        if row[0] is not None
    }

    asset_rows = conn.execute(
        sa.text(
            "SELECT ticker, asset_type, currency, sector, price_unit, metrics_payload FROM assets"
        )
    ).fetchall()

    for ticker, raw_type, raw_curr, raw_sector, raw_unit, raw_payload in asset_rows:
        t_upper = str(ticker).strip().upper()
        new_type = _resolve_asset_type(t_upper, raw_type)
        new_sector = _normalize_sector(raw_sector)
        new_unit = 100 if new_type in _FIXED_INCOME_TYPES else 1

        new_curr = str(raw_curr or "ARS").strip().upper()
        if t_upper in _ARS_USD_SOVEREIGN_D_SET:
            new_curr = "USD"
        elif t_upper == "GD35" and new_curr == "USD" and "GD35" not in held_tickers:
            new_curr = "ARS"

        payload_changed = False
        new_payload_db = raw_payload
        if new_type in _FIXED_INCOME_TYPES and raw_payload is not None:
            parsed_payload = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload)
            )
            if isinstance(parsed_payload, dict) and (
                "reference_price" in parsed_payload or "current_price" in parsed_payload
            ):
                parsed_payload.pop("reference_price", None)
                parsed_payload.pop("current_price", None)
                payload_changed = True
                new_payload_db = json.dumps(parsed_payload)

        if (
            new_type != raw_type
            or new_sector != raw_sector
            or new_unit != raw_unit
            or new_curr != raw_curr
            or payload_changed
        ):
            if payload_changed:
                if is_pg:
                    conn.execute(
                        sa.text(
                            "UPDATE assets SET asset_type = :at, sector = :sec, price_unit = :pu, "
                            "currency = :cur, metrics_payload = CAST(:mp AS json) WHERE ticker = :t"
                        ),
                        {
                            "at": new_type,
                            "sec": new_sector,
                            "pu": new_unit,
                            "cur": new_curr,
                            "mp": new_payload_db,
                            "t": ticker,
                        },
                    )
                else:
                    conn.execute(
                        sa.text(
                            "UPDATE assets SET asset_type = :at, sector = :sec, price_unit = :pu, "
                            "currency = :cur, metrics_payload = :mp WHERE ticker = :t"
                        ),
                        {
                            "at": new_type,
                            "sec": new_sector,
                            "pu": new_unit,
                            "cur": new_curr,
                            "mp": new_payload_db,
                            "t": ticker,
                        },
                    )
            else:
                conn.execute(
                    sa.text(
                        "UPDATE assets SET asset_type = :at, sector = :sec, price_unit = :pu, "
                        "currency = :cur WHERE ticker = :t"
                    ),
                    {
                        "at": new_type,
                        "sec": new_sector,
                        "pu": new_unit,
                        "cur": new_curr,
                        "t": ticker,
                    },
                )

    # 4. Scale conversion for ARS_USD_SOVEREIGNS denominated in ARS
    sovereigns_sql = _sql_in_list(_ARS_USD_SOVEREIGNS)
    res_scale = conn.execute(
        sa.text(
            f"""
            UPDATE holdings
            SET average_buy_price = CASE
                    WHEN average_buy_price > 0 AND average_buy_price < {threshold}
                    THEN ROUND(average_buy_price * 100, 8)
                    ELSE average_buy_price
                END,
                current_price = CASE
                    WHEN current_price > 0 AND current_price < {threshold}
                    THEN ROUND(current_price * 100, 8)
                    ELSE current_price
                END
            WHERE asset_ticker IN (
                SELECT ticker FROM assets
                WHERE UPPER(ticker) IN {sovereigns_sql} AND UPPER(currency) = 'ARS'
            )
              AND (
                  (average_buy_price > 0 AND average_buy_price < {threshold})
                  OR (current_price > 0 AND current_price < {threshold})
              )
            """
        )
    )
    logger.info("006_normalize_asset_taxonomy converted %d sovereign ARS holding(s) to c/100 VN", res_scale.rowcount or 0)

    # 6. Flag price_scale_unverified on fixed income outside ARS_USD_SOVEREIGNS & D species
    exempt_sql = _sql_in_list(_ARS_USD_SOVEREIGNS + _ARS_USD_SOVEREIGN_D_SPECIES)
    true_literal = "true" if is_pg else "1"
    res_flagged = conn.execute(
        sa.text(
            f"""
            UPDATE holdings
            SET price_scale_unverified = {true_literal}
            WHERE (average_buy_price > 0 OR current_price > 0)
              AND asset_ticker IN (
                  SELECT ticker FROM assets
                  WHERE price_unit = 100 AND UPPER(ticker) NOT IN {exempt_sql}
              )
            """
        )
    )
    logger.info("006_normalize_asset_taxonomy flagged %d fixed-income holding(s) as price_scale_unverified", res_flagged.rowcount or 0)

    # 7. Cancel active orders
    res_cancelled = conn.execute(
        sa.text(
            f"""
            UPDATE rebalance_orders
            SET status = 'CANCELLED',
                justification = COALESCE(justification, '') || :suffix
            WHERE UPPER(status) NOT IN {_TERMINAL_STATUSES_SQL}
            """
        ),
        {"suffix": _CANCEL_REASON_SUFFIX},
    )
    logger.info("006_normalize_asset_taxonomy cancelled %d active order(s)", res_cancelled.rowcount or 0)


def upgrade() -> None:
    previous = _begin_pg_guard()
    if context.is_offline_mode():
        _upgrade_offline_postgresql()
    else:
        _upgrade_online(op.get_bind())
    _end_pg_guard(previous)


def downgrade() -> None:
    dialect_name = op.get_context().dialect.name
    if context.is_offline_mode() and dialect_name == "sqlite":
        raise RuntimeError(
            "Offline --sql downgrade of 006_normalize_asset_taxonomy is not supported on SQLite "
            "because the active order guard cannot be emitted as executable SQL."
        )

    previous = _begin_pg_guard()

    if context.is_offline_mode():
        op.execute(_downgrade_guard_do_block())
    else:
        _assert_downgrade_safe(op.get_bind())

    sovereigns_sql = _sql_in_list(_ARS_USD_SOVEREIGNS)
    threshold = int(_SOVEREIGN_SCALE_THRESHOLD)
    false_literal = "false" if dialect_name == "postgresql" else "0"

    op.execute(
        f"""
        UPDATE holdings
        SET average_buy_price = CASE
                WHEN average_buy_price >= {threshold}
                THEN ROUND(average_buy_price / 100.0, 8)
                ELSE average_buy_price
            END,
            current_price = CASE
                WHEN current_price >= {threshold}
                THEN ROUND(current_price / 100.0, 8)
                ELSE current_price
            END
        WHERE asset_ticker IN (
            SELECT ticker FROM assets
            WHERE UPPER(ticker) IN {sovereigns_sql} AND UPPER(currency) = 'ARS'
        )
        """
    )

    op.execute(f"UPDATE holdings SET price_scale_unverified = {false_literal}")

    _end_pg_guard(previous)
