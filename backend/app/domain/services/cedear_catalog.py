"""
Single source of truth for confirmed BYMA CEDEAR conversion ratios (L-09, T-2.1.5).

Pure Layer 1 module: standard library only, zero framework, HTTP, or SQLAlchemy imports.
Source: BYMA "CEDEARs Negociables en BYMA" updated 2026-12-22, consulted 2026-12-26:
https://cdn.prod.website-files.com/6697a441a50c6b926e1972e0/6b2ae04ab51e41930abf521b_BYMA-CEDEARs-2026_12_22.pdf
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import MappingProxyType

BYMA_CEDEAR_LIST_DATE: date = date(2026, 12, 22)
BYMA_CEDEAR_SOURCE_URL: str = (
    "https://cdn.prod.website-files.com/6697a441a50c6b926e1972e0/"
    "6b2ae04ab51e41930abf521b_BYMA-CEDEARs-2026_12_22.pdf"
)
BYMA_CEDEAR_SOURCE_LABEL: str = "BYMA CEDEARs Negociables (2026-12-22)"


@dataclass(frozen=True, slots=True)
class CedearSpec:
    """Immutable specification of a BYMA CEDEAR conversion ratio (CEDEARs per 1 US share)."""

    ticker: str
    underlying_ticker: str
    ratio: Decimal
    verified_at: date
    source_label: str
    is_confirmed: bool = True

    def __post_init__(self) -> None:
        norm_ticker = self.ticker.strip().upper()
        norm_underlying = self.underlying_ticker.strip().upper()
        if not norm_ticker or not norm_underlying:
            raise ValueError("ticker and underlying_ticker must be non-empty strings")
        object.__setattr__(self, "ticker", norm_ticker)
        object.__setattr__(self, "underlying_ticker", norm_underlying)

        if isinstance(self.ratio, bool) or not isinstance(self.ratio, Decimal):
            raise TypeError(f"CedearSpec.ratio must be a Decimal, got {type(self.ratio).__name__}")
        if not self.ratio.is_finite():
            raise ValueError(f"CedearSpec.ratio must be finite, got {self.ratio!r}")
        if self.is_confirmed and self.ratio <= Decimal("0"):
            raise ValueError(
                f"Confirmed CedearSpec.ratio must be strictly positive, got {self.ratio!r}"
            )


def _confirmed(ticker: str, ratio: str, underlying: str | None = None) -> tuple[str, CedearSpec]:
    sym = ticker.strip().upper()
    return sym, CedearSpec(
        ticker=sym,
        underlying_ticker=(underlying or sym).strip().upper(),
        ratio=Decimal(ratio),
        verified_at=BYMA_CEDEAR_LIST_DATE,
        source_label=BYMA_CEDEAR_SOURCE_LABEL,
        is_confirmed=True,
    )


CEDEAR_SPECS: Mapping[str, CedearSpec] = MappingProxyType(
    dict(
        [
            _confirmed("AAPL", "20"),
            _confirmed("NVDA", "24"),
            _confirmed("MSFT", "30"),
            _confirmed("SPY", "60"),
            _confirmed("QQQ", "20"),
            _confirmed("MELI", "120"),
            _confirmed("KO", "5"),
            _confirmed("TSLA", "15"),
            _confirmed("AMZN", "144"),
            _confirmed("GOOGL", "58"),
        ]
    )
)


def get_cedear_spec(ticker: str) -> CedearSpec | None:
    """Return the confirmed CedearSpec for ticker (case-insensitive), or None."""
    if not isinstance(ticker, str):
        return None
    return CEDEAR_SPECS.get(ticker.strip().upper())
