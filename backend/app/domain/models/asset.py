from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import Enum

from app.domain.models.fx import Currency

_EXACT_SCALE = Decimal("0.00000001")
_INTERMEDIATE_PRECISION = 38

VALID_PRICE_UNITS: frozenset[int] = frozenset({1, 100})


def _to_optional_decimal(val: Decimal | float | int | str | None) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val)).quantize(_EXACT_SCALE, rounding=ROUND_HALF_UP)


def gross_amount(
    quantity: Decimal | int | float | str,
    price: Decimal | int | float | str,
    price_unit: int = 1,
) -> Decimal:
    """
    Compute exact unrounded gross value in native currency, dividing once by price_unit.
    """
    if isinstance(price_unit, bool) or price_unit not in VALID_PRICE_UNITS:
        raise ValueError(f"price_unit must be 1 or 100, got {price_unit!r}")
    qty = quantity if isinstance(quantity, Decimal) else Decimal(str(quantity))
    px = price if isinstance(price, Decimal) else Decimal(str(price))
    with localcontext() as ctx:
        ctx.prec = _INTERMEDIATE_PRECISION
        return (qty / Decimal(price_unit)) * px


def rescale_quote_price(price: Decimal, from_unit: int, to_unit: int) -> Decimal:
    """
    Express a quote given per ``from_unit`` nominals per ``to_unit`` nominals instead.
    The gross amount of any quantity stays the same.
    """
    if from_unit not in VALID_PRICE_UNITS or to_unit not in VALID_PRICE_UNITS:
        raise ValueError(f"price units must be 1 or 100, got {from_unit!r} and {to_unit!r}")
    if from_unit == to_unit:
        return price
    with localcontext() as ctx:
        ctx.prec = _INTERMEDIATE_PRECISION
        return (price * Decimal(to_unit) / Decimal(from_unit)).quantize(
            _EXACT_SCALE, rounding=ROUND_HALF_UP
        )


class AssetType(str, Enum):
    """Classification of financial instruments supported by InvestAI."""

    EQUITY = "EQUITY"  # Local Argentine Equities (Acciones)
    CEDEAR = "CEDEAR"  # Argentine Depositary Receipts
    BOND_SOVEREIGN = "BOND_SOVEREIGN"  # Sovereign Government Bonds (ej. AL30, GD30)
    BOND_CORPORATE = "BOND_CORPORATE"  # Corporate Bonds / Obligaciones Negociables (ONs)
    TREASURY_BILL = "TREASURY_BILL"  # Short-term Treasury Bills (LECAPs, BONCAPs)
    CASH = "CASH"  # Liquid cash balance
    UNKNOWN = "UNKNOWN"  # Unclassified / unrecognized instrument


FIXED_INCOME_ASSET_TYPES: frozenset[AssetType] = frozenset(
    {
        AssetType.BOND_SOVEREIGN,
        AssetType.BOND_CORPORATE,
        AssetType.TREASURY_BILL,
    }
)


class Sector(str, Enum):
    """Economic and market sectors for exposure control."""

    TECHNOLOGY = "TECHNOLOGY"
    FINANCIAL_SERVICES = "FINANCIAL_SERVICES"
    ENERGY = "ENERGY"
    HEALTHCARE = "HEALTHCARE"
    CONSUMER_CYCLICAL = "CONSUMER_CYCLICAL"
    CONSUMER_DEFENSIVE = "CONSUMER_DEFENSIVE"
    INDUSTRIALS = "INDUSTRIALS"
    BASIC_MATERIALS = "BASIC_MATERIALS"
    UTILITIES = "UTILITIES"
    REAL_ESTATE = "REAL_ESTATE"
    COMMUNICATION_SERVICES = "COMMUNICATION_SERVICES"
    GOVERNMENT = "GOVERNMENT"  # For Sovereign Fixed Income
    CASH_EQUIVALENT = "CASH_EQUIVALENT"
    INDEX_ETF = "INDEX_ETF"
    OTHER = "OTHER"


_ASSET_TYPE_MAP: dict[str, AssetType] = {
    "STOCK": AssetType.EQUITY,
    "EQUITY": AssetType.EQUITY,
    "ACCION": AssetType.EQUITY,
    "CEDEAR": AssetType.CEDEAR,
    "BOND": AssetType.BOND_SOVEREIGN,
    "BOND_SOVEREIGN": AssetType.BOND_SOVEREIGN,
    "SOVEREIGN_BOND": AssetType.BOND_SOVEREIGN,
    "BONO": AssetType.BOND_SOVEREIGN,
    "BOND_CORPORATE": AssetType.BOND_CORPORATE,
    "CORPORATE_BOND": AssetType.BOND_CORPORATE,
    "ON": AssetType.BOND_CORPORATE,
    "TREASURY_BILL": AssetType.TREASURY_BILL,
    "LETRA": AssetType.TREASURY_BILL,
    "LECAP": AssetType.TREASURY_BILL,
    "BONCAP": AssetType.TREASURY_BILL,
    "CASH": AssetType.CASH,
    "UNKNOWN": AssetType.UNKNOWN,
}

_SECTOR_MAP: dict[str, Sector] = {
    "FINANCIALS": Sector.FINANCIAL_SERVICES,
    "FINANCIAL_SERVICES": Sector.FINANCIAL_SERVICES,
    "MATERIALS": Sector.BASIC_MATERIALS,
    "BASIC_MATERIALS": Sector.BASIC_MATERIALS,
    "REAL ESTATE & AGRO": Sector.REAL_ESTATE,
    "REAL_ESTATE": Sector.REAL_ESTATE,
    "CONGLOMERATES": Sector.INDUSTRIALS,
    "INDUSTRIALS": Sector.INDUSTRIALS,
    "CONSUMER": Sector.CONSUMER_DEFENSIVE,
    "CONSUMER STAPLES": Sector.CONSUMER_DEFENSIVE,
    "CONSUMER_DEFENSIVE": Sector.CONSUMER_DEFENSIVE,
    "CONSUMER DISCRETIONARY": Sector.CONSUMER_CYCLICAL,
    "AUTOMOTIVE": Sector.CONSUMER_CYCLICAL,
    "CONSUMER_CYCLICAL": Sector.CONSUMER_CYCLICAL,
    "SOVEREIGN": Sector.GOVERNMENT,
    "SOVEREIGN_BOND": Sector.GOVERNMENT,
    "GOVERNMENT": Sector.GOVERNMENT,
    "INDEX ETF": Sector.INDEX_ETF,
    "INDEX_ETF": Sector.INDEX_ETF,
    "TECHNOLOGY": Sector.TECHNOLOGY,
    "ENERGY": Sector.ENERGY,
    "HEALTHCARE": Sector.HEALTHCARE,
    "UTILITIES": Sector.UTILITIES,
    "COMMUNICATION_SERVICES": Sector.COMMUNICATION_SERVICES,
    "CASH_EQUIVALENT": Sector.CASH_EQUIVALENT,
    "OTHER": Sector.OTHER,
}


def normalize_asset_type(raw: str | AssetType | None) -> AssetType:
    """Normalize an external or legacy asset type string into a canonical AssetType."""
    if isinstance(raw, AssetType):
        return raw
    if not raw:
        return AssetType.UNKNOWN
    key = " ".join(str(raw).strip().upper().split())
    return _ASSET_TYPE_MAP.get(key, AssetType.UNKNOWN)


def normalize_sector(raw: str | Sector | None) -> Sector:
    """Normalize an external or legacy sector string into a canonical Sector."""
    if isinstance(raw, Sector):
        return raw
    if not raw:
        return Sector.OTHER
    key = " ".join(str(raw).strip().upper().split())
    if key in _SECTOR_MAP:
        return _SECTOR_MAP[key]
    underscored = key.replace(" ", "_")
    return _SECTOR_MAP.get(underscored, Sector.OTHER)


def default_price_unit_for_type(asset_type: AssetType) -> int:
    """Return canonical BYMA quote unit: 100 for fixed income, 1 otherwise."""
    return 100 if asset_type in FIXED_INCOME_ASSET_TYPES else 1


# ============================================================================
# Canonical BYMA Instrument Universe & Classifier (Framework-Free)
# ============================================================================

ARS_USD_SOVEREIGNS: frozenset[str] = frozenset(
    {"AL29", "AL30", "AL35", "AL41", "AE38", "GD29", "GD30", "GD35", "GD38", "GD41", "GD46"}
)
ARS_USD_SOVEREIGN_D_SPECIES: frozenset[str] = frozenset(f"{t}D" for t in ARS_USD_SOVEREIGNS)

KNOWN_LOCAL_EQUITIES: frozenset[str] = frozenset(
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

KNOWN_CEDEAR_TICKERS: frozenset[str] = frozenset(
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

KNOWN_BOND_PREFIXES: tuple[str, ...] = (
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
    "S1",
    "S2",
    "S3",
    "T1",
    "T2",
    "LECAP",
    "BONCAP",
)

_SAFE_BOND_PREFIXES: tuple[str, ...] = tuple(p for p in KNOWN_BOND_PREFIXES if len(p) >= 3)
_TREASURY_PREFIXES: frozenset[str] = frozenset({"LECAP", "BONCAP"})

_RE_SOVEREIGN_PREFIX = re.compile(r"^(?:AL|GD|AE|TX|TV|TO)\d{2}")
_RE_TREASURY_BILL_PREFIX = re.compile(r"^[ST]\d{2}[A-Z]\d")
_RE_T2X_PREFIX = re.compile(r"^T2X\d")
_RE_CORPORATE_ON_PREFIX = re.compile(r"^(?:YMC|IRC|TLC|MTC)")


@dataclass(frozen=True)
class InstrumentClassification:
    """Canonical classification resolved for a BYMA ticker."""

    ticker: str
    asset_type: AssetType
    currency: Currency
    sector: Sector
    price_unit: int
    matched_by_rule: str


# Curated catalog entries: ticker -> (AssetType, Currency, Sector)
_CATALOG_CLASSIFICATIONS: dict[str, tuple[AssetType, Currency, Sector]] = {
    "GGAL": (AssetType.EQUITY, Currency.ARS, Sector.FINANCIAL_SERVICES),
    "YPFD": (AssetType.EQUITY, Currency.ARS, Sector.ENERGY),
    "PAMP": (AssetType.EQUITY, Currency.ARS, Sector.ENERGY),
    "BMA": (AssetType.EQUITY, Currency.ARS, Sector.FINANCIAL_SERVICES),
    "ALUA": (AssetType.EQUITY, Currency.ARS, Sector.BASIC_MATERIALS),
    "TXAR": (AssetType.EQUITY, Currency.ARS, Sector.BASIC_MATERIALS),
    "CRES": (AssetType.EQUITY, Currency.ARS, Sector.BASIC_MATERIALS),
    "CEPU": (AssetType.EQUITY, Currency.ARS, Sector.UTILITIES),
    "EDN": (AssetType.EQUITY, Currency.ARS, Sector.UTILITIES),
    "COME": (AssetType.EQUITY, Currency.ARS, Sector.ENERGY),
    "AAPL": (AssetType.CEDEAR, Currency.ARS, Sector.TECHNOLOGY),
    "MSFT": (AssetType.CEDEAR, Currency.ARS, Sector.TECHNOLOGY),
    "NVDA": (AssetType.CEDEAR, Currency.ARS, Sector.TECHNOLOGY),
    "GOOGL": (AssetType.CEDEAR, Currency.ARS, Sector.TECHNOLOGY),
    "AMZN": (AssetType.CEDEAR, Currency.ARS, Sector.CONSUMER_DEFENSIVE),
    "MELI": (AssetType.CEDEAR, Currency.ARS, Sector.TECHNOLOGY),
    "TSLA": (AssetType.CEDEAR, Currency.ARS, Sector.CONSUMER_DEFENSIVE),
    "KO": (AssetType.CEDEAR, Currency.ARS, Sector.CONSUMER_DEFENSIVE),
    "SPY": (AssetType.CEDEAR, Currency.ARS, Sector.INDEX_ETF),
    "QQQ": (AssetType.CEDEAR, Currency.ARS, Sector.INDEX_ETF),
    "VISTA": (AssetType.CEDEAR, Currency.ARS, Sector.ENERGY),
    "AL30": (AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT),
    "AL30D": (AssetType.BOND_SOVEREIGN, Currency.USD, Sector.GOVERNMENT),
    "GD30": (AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT),
    "GD30D": (AssetType.BOND_SOVEREIGN, Currency.USD, Sector.GOVERNMENT),
    "AE38": (AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT),
    "AE38D": (AssetType.BOND_SOVEREIGN, Currency.USD, Sector.GOVERNMENT),
    "GD35": (AssetType.BOND_SOVEREIGN, Currency.ARS, Sector.GOVERNMENT),
}


def classify_byma_instrument(
    ticker: str,
    declared_type: str | AssetType | None = None,
) -> InstrumentClassification:
    """
    Classify a BYMA instrument deterministically using three ordered rules:
    1. Curated catalog, KNOWN_LOCAL_EQUITIES, and KNOWN_CEDEAR_TICKERS.
    2. Strict fixed-income ticker prefixes/patterns (never bare AL/TX/S/LE).
    3. Normalized declared_type if valid; otherwise UNKNOWN with price_unit=1.
    """
    t = (ticker or "").strip().upper()

    # Rule 1: catalog, known local equities, known CEDEARs
    if t in _CATALOG_CLASSIFICATIONS:
        at, cur, sec = _CATALOG_CLASSIFICATIONS[t]
        return InstrumentClassification(
            ticker=t,
            asset_type=at,
            currency=cur,
            sector=sec,
            price_unit=default_price_unit_for_type(at),
            matched_by_rule="catalog",
        )
    if t in KNOWN_LOCAL_EQUITIES:
        return InstrumentClassification(
            ticker=t,
            asset_type=AssetType.EQUITY,
            currency=Currency.ARS,
            sector=Sector.OTHER,
            price_unit=1,
            matched_by_rule="known_local_equity",
        )
    if t in KNOWN_CEDEAR_TICKERS:
        return InstrumentClassification(
            ticker=t,
            asset_type=AssetType.CEDEAR,
            currency=Currency.ARS,
            sector=Sector.OTHER,
            price_unit=1,
            matched_by_rule="known_cedear",
        )

    # Rule 2: strict fixed-income patterns at start of ticker
    is_usd_sovereign_d = t in ARS_USD_SOVEREIGN_D_SPECIES or (
        len(t) == 5 and t[:4] in ARS_USD_SOVEREIGNS and t[4] in {"D", "C"}
    )
    if _RE_SOVEREIGN_PREFIX.match(t) or _RE_T2X_PREFIX.match(t):
        return InstrumentClassification(
            ticker=t,
            asset_type=AssetType.BOND_SOVEREIGN,
            currency=Currency.USD if is_usd_sovereign_d else Currency.ARS,
            sector=Sector.GOVERNMENT,
            price_unit=100,
            matched_by_rule="fixed_income_pattern",
        )
    if _RE_TREASURY_BILL_PREFIX.match(t):
        return InstrumentClassification(
            ticker=t,
            asset_type=AssetType.TREASURY_BILL,
            currency=Currency.ARS,
            sector=Sector.GOVERNMENT,
            price_unit=100,
            matched_by_rule="fixed_income_pattern",
        )
    if _RE_CORPORATE_ON_PREFIX.match(t):
        on_currency = Currency.USD if t.endswith("D") else Currency.ARS
        return InstrumentClassification(
            ticker=t,
            asset_type=AssetType.BOND_CORPORATE,
            currency=on_currency,
            sector=Sector.OTHER,
            price_unit=100,
            matched_by_rule="fixed_income_pattern",
        )
    for pref in _SAFE_BOND_PREFIXES:
        if t.startswith(pref):
            if pref in _TREASURY_PREFIXES:
                return InstrumentClassification(
                    ticker=t,
                    asset_type=AssetType.TREASURY_BILL,
                    currency=Currency.ARS,
                    sector=Sector.GOVERNMENT,
                    price_unit=100,
                    matched_by_rule="fixed_income_pattern",
                )
            return InstrumentClassification(
                ticker=t,
                asset_type=AssetType.BOND_SOVEREIGN,
                currency=Currency.USD if is_usd_sovereign_d else Currency.ARS,
                sector=Sector.GOVERNMENT,
                price_unit=100,
                matched_by_rule="fixed_income_pattern",
            )

    # Rule 3: normalized declared_type, else UNKNOWN with price_unit=1
    if declared_type is not None:
        normalized = normalize_asset_type(declared_type)
        if normalized != AssetType.UNKNOWN:
            sec = (
                Sector.GOVERNMENT
                if normalized in {AssetType.BOND_SOVEREIGN, AssetType.TREASURY_BILL}
                else Sector.OTHER
            )
            return InstrumentClassification(
                ticker=t,
                asset_type=normalized,
                currency=Currency.ARS,
                sector=sec,
                price_unit=default_price_unit_for_type(normalized),
                matched_by_rule="declared_type",
            )

    return InstrumentClassification(
        ticker=t,
        asset_type=AssetType.UNKNOWN,
        currency=Currency.ARS,
        sector=Sector.OTHER,
        price_unit=1,
        matched_by_rule="unknown",
    )


@dataclass(frozen=True)
class Asset:
    """
    Pure Domain representation of a financial asset.
    Framework-agnostic immutable Value Object.
    """

    ticker: str
    name: str
    asset_type: AssetType
    currency: Currency
    sector: Sector = Sector.OTHER
    country: str = "AR"
    cedear_ratio: Decimal | None = None
    underlying_ticker: str | None = None
    price_unit: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "cedear_ratio", _to_optional_decimal(self.cedear_ratio))
        if isinstance(self.price_unit, bool) or self.price_unit not in VALID_PRICE_UNITS:
            raise ValueError(f"Asset.price_unit must be 1 or 100, got {self.price_unit!r}")

    @property
    def is_fixed_income(self) -> bool:
        """Returns True if the asset is a fixed income instrument (bonds, bills)."""
        return self.asset_type in FIXED_INCOME_ASSET_TYPES

    @property
    def is_equity(self) -> bool:
        """Returns True if the asset represents equity exposure (stocks, CEDEARs)."""
        return self.asset_type in {AssetType.EQUITY, AssetType.CEDEAR}

    @property
    def is_cedear(self) -> bool:
        """Returns True if the instrument is a CEDEAR with underlying ratio."""
        return self.asset_type == AssetType.CEDEAR and self.cedear_ratio is not None
