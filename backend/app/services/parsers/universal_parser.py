import io
import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import pandas as pd
from pydantic import ValidationError

from app.domain.models.asset import (
    Asset,
    AssetType,
    Currency,
    classify_byma_instrument,
)
from app.domain.models.portfolio import Holding
from app.domain.services.portfolio_valuation import normalize_imported_bond_prices
from app.schemas.ingestion import RawHoldingRecord

_PARSER_QUANTIZE: Decimal = Decimal("0.00000001")
_PARSER_CEILING: Decimal = Decimal("1000000000000")


@dataclass(frozen=True)
class RowScaleEvidence:
    """Prices and totals exactly as the file reports them, before any scale conversion."""

    purchase_price: Decimal | None
    current_price: Decimal | None
    current_total: Decimal | None
    initial_total: Decimal | None


@dataclass
class IngestionReport:
    """Report detailing the result of the ingestion and parsing process."""

    total_rows: int = 0
    valid_records_count: int = 0
    discarded_records_count: int = 0
    holdings: list[Holding] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scale_verified_by_ticker: dict[str, bool] = field(default_factory=dict)
    scale_evidence_by_ticker: dict[str, RowScaleEvidence] = field(default_factory=dict)
    # Tickers whose currency the file does not say (the holding carries the ARS default)
    tickers_without_currency: set[str] = field(default_factory=set)

    @property
    def is_successful(self) -> bool:
        """True if all rows were parsed cleanly with at least one valid record."""
        return self.discarded_records_count == 0 and self.valid_records_count > 0

    @property
    def has_partial_errors(self) -> bool:
        """True if some rows succeeded while others failed."""
        return self.discarded_records_count > 0 and self.valid_records_count > 0


class BaseHoldingParser(ABC):
    """Abstract Base Class for tabular portfolio holding ingestion."""

    @abstractmethod
    def parse(self, content: bytes, file_format: str = "csv") -> IngestionReport:
        """Parses raw bytes from CSV or Excel into normalized domain holdings."""
        pass


class UniversalHoldingParser(BaseHoldingParser):
    """
    Universal, broker-agnostic parser for tabular holding reports.
    Provides adaptive fuzzy header resolution, Latin decimal parsing,
    asset classification inference, and row-level fault tolerance.
    """

    KNOWN_SOVEREIGN = (
        "AL30",
        "GD30",
        "AL29",
        "GD29",
        "AL35",
        "GD35",
        "AE38",
        "GD38",
        "AL41",
        "GD41",
        "GD46",
        "TX26",
        "TX28",
        "T2V4",
        "TV24",
        "TO26",
        "DICP",
        "PARP",
    )

    KNOWN_LOCAL_EQUITIES = {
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

    COLUMN_SYNONYMS = {
        "ticker": [
            "ticker",
            "simbolo",
            "especie",
            "codigo",
            "activo",
            "symbol",
            "cod_especie",
            "instrumento",
            "columna_cod",
            "columnacod",
        ],
        "quantity": [
            "cantidad",
            "nominales",
            "titulos",
            "shares",
            "quantity",
            "posicion",
            "cantidad_titulos",
            "columna_q",
            "columnaq",
        ],
        "purchase_price": [
            "precio compra",
            "preciocompra",
            "costo",
            "precio promedio",
            "preciopromedio",
            "precio_promedio",
            "ppc",
            "precio de compra",
            "purchase_price",
            "buy_price",
            "columna_p",
            "columnap",
        ],
        "current_price": [
            "precio actual",
            "precioactual",
            "cotizacion",
            "precio mercado",
            "preciomercado",
            "precio_mercado",
            "ult precio",
            "ult_precio",
            "current_price",
            "market_price",
            "precio",
        ],
        "current_total": [
            "valor actual",
            "valoractual",
            "importe",
            "monto",
            "valuacion",
            "total",
            "monto total",
            "importe total",
            "valor mercado",
        ],
        "initial_total": [
            "valor inicial",
            "valorinicial",
            "monto inicial",
            "importe inicial",
            "costo total",
        ],
        "currency": ["moneda", "divisa", "currency"],
        "market": ["mercado", "plaza", "market"],
        "asset_type": ["tipo", "tipo activo", "tipo_activo", "asset_type", "clase"],
    }

    def __init__(self, column_mapping: dict[str, str] | None = None) -> None:
        self.custom_mapping = column_mapping or {}

    def _normalize_col_name(self, col: str) -> str:
        c = str(col).lower().strip()
        c = re.sub(r"[\s_]+", "", c)
        return c

    def _resolve_columns(self, available_columns: list[str]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        norm_available = {self._normalize_col_name(c): c for c in available_columns}

        # Apply custom overrides first
        for target, custom_name in self.custom_mapping.items():
            if custom_name in available_columns:
                resolved[target] = custom_name
            else:
                norm_c = self._normalize_col_name(custom_name)
                if norm_c in norm_available:
                    resolved[target] = norm_available[norm_c]

        # Match synonyms
        for target, synonyms in self.COLUMN_SYNONYMS.items():
            if target in resolved:
                continue
            for syn in synonyms:
                norm_syn = self._normalize_col_name(syn)
                if norm_syn in norm_available:
                    resolved[target] = norm_available[norm_syn]
                    break

        return resolved

    def _parse_numeric(self, val: Any) -> Decimal:
        if val is None or isinstance(val, bool) or pd.isna(val):
            raise ValueError("Valor nulo, booleano o vacío.")
        if isinstance(val, Decimal):
            dec = val
        elif isinstance(val, int):
            dec = Decimal(val)
        elif isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError("Valor numérico no finito.")
            dec = Decimal(str(val))
        else:
            s = str(val).strip()
            if not s:
                raise ValueError("Cadena numérica vacía.")

            # Latin formatting: 1.850,50 -> 1850.50
            if "." in s and "," in s:
                dot_idx = s.rfind(".")
                comma_idx = s.rfind(",")
                if comma_idx > dot_idx:
                    s = s.replace(".", "").replace(",", ".")
                else:
                    s = s.replace(",", "")
            elif "," in s and "." not in s:
                s = s.replace(",", ".")

            try:
                dec = Decimal(s)
            except InvalidOperation as exc:
                raise ValueError(f"Formato numérico inválido: '{val}'") from exc

        if not dec.is_finite():
            raise ValueError("Valor numérico no finito.")
        quantized = dec.quantize(_PARSER_QUANTIZE, rounding=ROUND_HALF_UP)
        if abs(quantized) >= _PARSER_CEILING:
            raise ValueError("Valor numérico supera el techo permitido (< 10^12).")
        return quantized

    def _infer_asset_type(self, ticker: str, explicit_type: str | None = None) -> AssetType:
        return classify_byma_instrument(ticker, declared_type=explicit_type).asset_type

    def parse(self, content: bytes, file_format: str = "csv") -> IngestionReport:
        report = IngestionReport()

        try:
            if file_format.lower() in ("xlsx", "xls"):
                df = pd.read_excel(io.BytesIO(content), engine="openpyxl")
            else:
                # CSV with delimiter sniffing (comma, semicolon, tab)
                sample = content[:4096].decode("utf-8", errors="ignore")
                sep = ";" if sample.count(";") > sample.count(",") else ","
                df = pd.read_csv(io.BytesIO(content), sep=sep, dtype=object)
        except Exception as e:
            report.total_rows = 1
            report.discarded_records_count = 1
            report.errors.append(
                {
                    "error_type": "FILE_READ_ERROR",
                    "message": f"Error al decodificar el archivo: {str(e)}",
                }
            )
            return report

        report.total_rows = len(df)
        if report.total_rows == 0:
            return report

        col_map = self._resolve_columns(list(df.columns))

        if "ticker" not in col_map or "quantity" not in col_map:
            report.discarded_records_count = report.total_rows
            report.errors.append(
                {
                    "error_type": "MAPPING_ERROR",
                    "message": (
                        f"No se pudieron resolver las columnas obligatorias (ticker, cantidad). "
                        f"Columnas detectadas: {list(df.columns)}"
                    ),
                }
            )
            return report

        for idx, row in df.iterrows():
            row_idx = int(idx) + 1
            try:
                raw_ticker = row.get(col_map["ticker"])
                if pd.isna(raw_ticker) or not str(raw_ticker).strip():
                    raise ValueError(f"Fila {row_idx}: Ticker ausente o nulo.")
                ticker_str = str(raw_ticker).strip().upper()

                raw_qty = row.get(col_map["quantity"])
                quantity = self._parse_numeric(raw_qty)

                purchase_price_opt: Decimal | None = None
                if "purchase_price" in col_map and not pd.isna(row.get(col_map["purchase_price"])):
                    purchase_price_opt = self._parse_numeric(row.get(col_map["purchase_price"]))

                current_price_opt: Decimal | None = None
                if "current_price" in col_map and not pd.isna(row.get(col_map["current_price"])):
                    current_price_opt = self._parse_numeric(row.get(col_map["current_price"]))

                current_total_opt: Decimal | None = None
                if "current_total" in col_map and not pd.isna(row.get(col_map["current_total"])):
                    try:
                        current_total_opt = self._parse_numeric(row.get(col_map["current_total"]))
                    except ValueError:
                        current_total_opt = None

                initial_total_opt: Decimal | None = None
                if "initial_total" in col_map and not pd.isna(row.get(col_map["initial_total"])):
                    try:
                        initial_total_opt = self._parse_numeric(row.get(col_map["initial_total"]))
                    except ValueError:
                        initial_total_opt = None

                currency_val = "ARS"
                currency_declared = False
                if "currency" in col_map and not pd.isna(row.get(col_map["currency"])):
                    currency_declared = True
                    c_str = str(row.get(col_map["currency"])).strip().upper()
                    if "USD" in c_str:
                        currency_val = "USD"

                market_val = None
                if "market" in col_map and not pd.isna(row.get(col_map["market"])):
                    market_val = str(row.get(col_map["market"])).strip()

                asset_type_val = None
                if "asset_type" in col_map and not pd.isna(row.get(col_map["asset_type"])):
                    asset_type_val = str(row.get(col_map["asset_type"])).strip()

                classified = classify_byma_instrument(ticker_str, declared_type=asset_type_val)
                if classified.currency == Currency.USD:
                    # Dollar species (e.g. AL30D) settle in USD whatever the file omits
                    currency_val = "USD"
                    currency_declared = True
                scale_res = normalize_imported_bond_prices(
                    ticker=ticker_str,
                    price_unit=classified.price_unit,
                    quantity=quantity,
                    purchase_price=purchase_price_opt,
                    current_price=current_price_opt,
                    current_total=current_total_opt,
                    initial_total=initial_total_opt,
                )
                if scale_res.warning is not None:
                    report.warnings.append(f"Row {row_idx}: {scale_res.warning}")
                report.scale_verified_by_ticker[ticker_str] = scale_res.scale_verified
                report.scale_evidence_by_ticker[ticker_str] = RowScaleEvidence(
                    purchase_price=purchase_price_opt,
                    current_price=current_price_opt,
                    current_total=current_total_opt,
                    initial_total=initial_total_opt,
                )
                if currency_declared:
                    report.tickers_without_currency.discard(ticker_str)
                else:
                    report.tickers_without_currency.add(ticker_str)

                purchase_price = (
                    scale_res.purchase_price
                    if scale_res.purchase_price is not None
                    else Decimal("0")
                )
                current_price = (
                    scale_res.current_price
                    if scale_res.current_price is not None
                    else purchase_price
                )

                raw_record = RawHoldingRecord(
                    ticker=ticker_str,
                    quantity=quantity,
                    purchase_price=purchase_price,
                    current_price=current_price,
                    currency=currency_val,
                    market=market_val,
                    asset_type=asset_type_val,
                )

                holding_curr = Currency.USD if raw_record.currency == "USD" else Currency.ARS

                asset = Asset(
                    ticker=raw_record.ticker,
                    name=raw_record.ticker,
                    asset_type=classified.asset_type,
                    currency=holding_curr,
                    sector=classified.sector,
                    price_unit=classified.price_unit,
                )

                holding = Holding(
                    asset=asset,
                    quantity=raw_record.quantity,
                    average_buy_price=raw_record.purchase_price,
                    current_price=raw_record.current_price,
                    currency=holding_curr,
                )

                report.holdings.append(holding)
                report.valid_records_count += 1

            except (ValidationError, ValueError, Exception) as err:
                report.discarded_records_count += 1
                report.errors.append(
                    {
                        "row": row_idx,
                        "ticker": str(row.get(col_map.get("ticker", ""), "")),
                        "error_type": "ROW_VALIDATION_ERROR",
                        "detail": str(err),
                    }
                )

        return report
