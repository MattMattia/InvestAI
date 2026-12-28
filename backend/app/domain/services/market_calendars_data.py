"""
Versioned holiday and early-close tables for BYMA and US equities (L-08, T-2.1.2).

Pure Layer 1 data module: standard library only, zero framework or I/O imports.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from functools import lru_cache

BYMA_COMPLETE_YEARS: frozenset[int] = frozenset({2024, 2025, 2026})
BYMA_TABULATED_YEARS: frozenset[int] = frozenset({2024, 2025, 2026, 2027})

US_COMPLETE_YEARS: frozenset[int] = frozenset({2024, 2025, 2026, 2027})
US_TABULATED_YEARS: frozenset[int] = frozenset({2024, 2025, 2026, 2027})

# Fallback immovable Argentine national holidays used outside BYMA_TABULATED_YEARS.
_BYMA_FALLBACK_FIXED_MD: frozenset[tuple[int, int]] = frozenset(
    {
        (1, 1),  # New Year's Day
        (3, 24),  # Day of Remembrance for Truth and Justice
        (4, 2),  # Day of the Veterans and Fallen of the Malvinas War
        (5, 1),  # Labor Day
        (5, 25),  # May Revolution Day
        (6, 20),  # Flag Day
        (7, 9),  # Independence Day
        (12, 8),  # Immaculate Conception
        (12, 25),  # Christmas Day
    }
)


def _byma_fixed_with_year_end(year: int) -> set[date]:
    return {
        date(year, 1, 1),
        date(year, 3, 24),
        date(year, 4, 2),
        date(year, 5, 1),
        date(year, 5, 25),
        date(year, 6, 20),
        date(year, 7, 9),
        date(year, 12, 8),
        date(year, 12, 25),
        date(year, 12, 31),
    }


BYMA_HOLIDAYS_BY_YEAR: dict[int, frozenset[date]] = {
    2024: frozenset(
        _byma_fixed_with_year_end(2024)
        | {
            date(2024, 2, 12),
            date(2024, 2, 13),
            date(2024, 3, 28),
            date(2024, 3, 29),
            date(2024, 4, 1),
            date(2024, 6, 17),
            date(2024, 6, 21),
            date(2024, 10, 11),
            date(2024, 11, 18),
        }
    ),
    2025: frozenset(
        _byma_fixed_with_year_end(2025)
        | {
            date(2025, 3, 3),
            date(2025, 3, 4),
            date(2025, 4, 17),
            date(2025, 4, 18),
            date(2025, 5, 2),
            date(2025, 6, 16),
            date(2025, 8, 18),
            date(2025, 10, 13),
            date(2025, 11, 24),
        }
    ),
    # Official BYMA 2026 no-trading calendar (settlement-only holidays remain trading days).
    2026: frozenset(
        {
            date(2026, 1, 1),
            date(2026, 2, 16),
            date(2026, 2, 17),
            date(2026, 3, 24),
            date(2026, 4, 2),
            date(2026, 4, 3),
            date(2026, 5, 1),
            date(2026, 5, 25),
            date(2026, 6, 15),
            date(2026, 7, 9),
            date(2026, 8, 17),
            date(2026, 10, 12),
            date(2026, 11, 9),
            date(2026, 11, 10),
            date(2026, 11, 23),
            date(2026, 12, 8),
            date(2026, 12, 25),
            date(2026, 12, 31),
        }
    ),
    # Provisional BYMA 2027 calendar (calendar_data_complete is False until official release).
    2027: frozenset(
        _byma_fixed_with_year_end(2027)
        | {
            date(2027, 2, 8),
            date(2027, 2, 9),
            date(2027, 3, 25),
            date(2027, 3, 26),
            date(2027, 6, 21),
            date(2027, 8, 16),
            date(2027, 10, 11),
            date(2027, 11, 22),
        }
    ),
}

BYMA_EARLY_CLOSES: dict[date, time] = {
    date(2025, 12, 24): time(15, 0),
    # Evidence from Yahoo Finance trades (last executions on AAPL, KO and GGAL at 14:59 ART);
    # BYMA only publishes 2026-12-24 as "sin liquidación, con negociación".
    date(2026, 12, 24): time(15, 0),
}

US_HOLIDAYS_BY_YEAR: dict[int, frozenset[date]] = {
    2024: frozenset(
        {
            date(2024, 1, 1),
            date(2024, 1, 15),
            date(2024, 2, 19),
            date(2024, 3, 29),
            date(2024, 5, 27),
            date(2024, 6, 19),
            date(2024, 7, 4),
            date(2024, 9, 2),
            date(2024, 11, 28),
            date(2024, 12, 25),
        }
    ),
    2025: frozenset(
        {
            date(2025, 1, 1),
            date(2025, 1, 9),
            date(2025, 1, 20),
            date(2025, 2, 17),
            date(2025, 4, 18),
            date(2025, 5, 26),
            date(2025, 6, 19),
            date(2025, 7, 4),
            date(2025, 9, 1),
            date(2025, 11, 27),
            date(2025, 12, 25),
        }
    ),
    2026: frozenset(
        {
            date(2026, 1, 1),
            date(2026, 1, 19),
            date(2026, 2, 16),
            date(2026, 4, 3),
            date(2026, 5, 25),
            date(2026, 6, 19),
            date(2026, 7, 3),
            date(2026, 7, 4),
            date(2026, 9, 7),
            date(2026, 11, 26),
            date(2026, 12, 25),
        }
    ),
    # 2027-12-31 is a trading day: Saturday New Year's Day (2028-01-01) is not shifted.
    2027: frozenset(
        {
            date(2027, 1, 1),
            date(2027, 1, 18),
            date(2027, 2, 15),
            date(2027, 3, 26),
            date(2027, 5, 31),
            date(2027, 6, 18),
            date(2027, 6, 19),
            date(2027, 7, 4),
            date(2027, 7, 5),
            date(2027, 9, 6),
            date(2027, 11, 25),
            date(2027, 12, 24),
            date(2027, 12, 25),
        }
    ),
}

US_EARLY_CLOSES: frozenset[date] = frozenset(
    {
        date(2024, 7, 3),
        date(2024, 11, 29),
        date(2024, 12, 24),
        date(2025, 7, 3),
        date(2025, 11, 28),
        date(2025, 12, 24),
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
    }
)


def easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-indexed) occurrence of weekday (0=Mon..6=Sun) in year/month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in year/month."""
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_us_fixed_holiday(
    year: int, month: int, day: int, *, shift_saturday: bool = True
) -> date:
    actual = date(year, month, day)
    if actual.weekday() == 5 and shift_saturday:
        return actual - timedelta(days=1)
    if actual.weekday() == 6:
        return actual + timedelta(days=1)
    return actual


@lru_cache(maxsize=64)
def byma_holidays_for_year(year: int) -> frozenset[date]:
    """Return tabulated BYMA holidays for known years or immovable national holidays otherwise."""
    if year in BYMA_HOLIDAYS_BY_YEAR:
        return BYMA_HOLIDAYS_BY_YEAR[year]
    return frozenset(date(year, month, day) for month, day in _BYMA_FALLBACK_FIXED_MD)


@lru_cache(maxsize=64)
def us_holidays_for_year(year: int) -> frozenset[date]:
    """Return tabulated US holidays for known years or NYSE/Nasdaq rule-based holidays otherwise."""
    if year in US_HOLIDAYS_BY_YEAR:
        return US_HOLIDAYS_BY_YEAR[year]

    holidays: set[date] = {
        # New Year's Day on Saturday is not shifted to Dec 31 of the preceding year.
        _observed_us_fixed_holiday(year, 1, 1, shift_saturday=False),
        nth_weekday_of_month(year, 1, 0, 3),  # Martin Luther King Jr. Day
        nth_weekday_of_month(year, 2, 0, 3),  # Washington's Birthday
        easter_sunday(year) - timedelta(days=2),  # Good Friday
        last_weekday_of_month(year, 5, 0),  # Memorial Day
        _observed_us_fixed_holiday(year, 7, 4),  # Independence Day
        nth_weekday_of_month(year, 9, 0, 1),  # Labor Day
        nth_weekday_of_month(year, 11, 3, 4),  # Thanksgiving Day
        _observed_us_fixed_holiday(year, 12, 25),  # Christmas Day
    }
    if year >= 2022:
        holidays.add(_observed_us_fixed_holiday(year, 6, 19))  # Juneteenth
    return frozenset(holidays)


def is_byma_holiday(target_date: date) -> bool:
    """Return True if target_date is a BYMA market holiday."""
    return target_date in byma_holidays_for_year(target_date.year)


def is_us_holiday(target_date: date) -> bool:
    """Return True if target_date is a NYSE/Nasdaq market holiday."""
    return target_date in us_holidays_for_year(target_date.year)


def byma_early_close(target_date: date) -> time | None:
    """Return BYMA early-close local time for target_date, or None on regular days."""
    return BYMA_EARLY_CLOSES.get(target_date)


def is_us_early_close(target_date: date) -> bool:
    """Return True if target_date is a scheduled US 13:00 ET early-close day."""
    return target_date in US_EARLY_CLOSES
