"""Turning raw text into typed values.

This is the only implementation of the casting rules. The suggestion checks and the clean-table builds
both call it, so a check can never pass a value that the build then rejects, or the other way round.

Every function takes text that is already trimmed and not empty, and returns the typed value or INVALID.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from app.rules.model import SWAPPABLE_DATE_FORMATS


class _Invalid:
    __slots__ = ()

    def __repr__(self) -> str:
        return "INVALID"


INVALID: Any = _Invalid()
"""Returned when a value can't be converted. A sentinel, not an exception: the checks convert
hundreds of thousands of values and most failures are expected data, not errors."""

INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1

# [0-9] rather than \d: \d also matches other scripts' digits, such as '١٢٣'.
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_LEADING_ZERO = re.compile(r"[+-]?0[0-9]")
_TRUE = frozenset({"y", "yes", "true", "t", "1"})
_FALSE = frozenset({"n", "no", "false", "f", "0"})
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}

# format -> (pattern, which group is day / month / year)
_DATE_PATTERNS: dict[str, tuple[re.Pattern[str], tuple[int, int, int]]] = {
    "DD/MM/YYYY": (re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})"), (1, 2, 3)),
    "MM/DD/YYYY": (re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})"), (2, 1, 3)),
    "DD-MM-YYYY": (re.compile(r"([0-9]{2})-([0-9]{2})-([0-9]{4})"), (1, 2, 3)),
    "MM-DD-YYYY": (re.compile(r"([0-9]{2})-([0-9]{2})-([0-9]{4})"), (2, 1, 3)),
    "YYYY-MM-DD": (re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"), (3, 2, 1)),
    "DD-Mon-YYYY": (re.compile(r"([0-9]{2})-([A-Za-z]{3})-([0-9]{4})"), (1, 2, 3)),
}


def to_text(raw: Any) -> str | None:
    """Normalise a raw JSON value to trimmed text. None means the value is missing.

    The brief says every raw value is a string; anything else is handled rather than crashing.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, (int, float)):
        return str(raw)
    return json.dumps(raw, ensure_ascii=False)


def cast_integer(text: str) -> int | Any:
    if not _INTEGER.fullmatch(text):
        return INVALID
    value = int(text)
    # Stored as BIGINT: a value that doesn't fit can't be loaded, so it doesn't convert.
    return value if INT64_MIN <= value <= INT64_MAX else INVALID


def cast_decimal(text: str) -> Decimal | Any:
    return Decimal(text) if _DECIMAL.fullmatch(text) else INVALID


def cast_boolean(text: str) -> bool | Any:
    low = text.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    return INVALID


def _date_parts(text: str, fmt: str) -> tuple[int, int, int] | None:
    """(year, month, day) if the text has the shape of the format, else None. Not yet a calendar check."""
    pattern, (di, mi, yi) = _DATE_PATTERNS[fmt]
    m = pattern.fullmatch(text)
    if m is None:
        return None
    month_text = m.group(mi)
    if fmt == "DD-Mon-YYYY":
        month = _MONTHS.get(month_text.lower())
        if month is None:
            return None
    else:
        month = int(month_text)
    return int(m.group(yi)), month, int(m.group(di))


def _real_date(year: int, month: int, day: int) -> dt.date | None:
    try:
        return dt.date(year, month, day)  # rejects 31/02, 29/02 outside leap years, year 0, month 13
    except ValueError:
        return None


def cast_date(text: str, fmt: str) -> dt.date | Any:
    parts = _date_parts(text, fmt)
    if parts is None:
        return INVALID
    value = _real_date(*parts)
    return INVALID if value is None else value


def is_day_month_swappable(text: str, fmt: str) -> bool:
    """True if a value that converts with fmt would also be a real date with day and month swapped.

    Only meaningful for the four DD/MM-style formats; others can't be read the other way round.
    """
    if fmt not in SWAPPABLE_DATE_FORMATS:
        return False
    parts = _date_parts(text, fmt)
    if parts is None:
        return False
    year, month, day = parts
    return _real_date(year, day, month) is not None


def has_leading_zero(text: str) -> bool:
    """'000123' and '07.5' have a leading zero followed by a digit; '0' and '0.5' don't."""
    return _LEADING_ZERO.match(text) is not None


def caster_for(column_type: str, fmt: str | None = None) -> Callable[[str], Any] | None:
    """The cast function for a column type, or None for text (text always converts)."""
    if column_type == "text":
        return None
    if column_type == "integer":
        return cast_integer
    if column_type == "decimal":
        return cast_decimal
    if column_type == "boolean":
        return cast_boolean
    if column_type == "date":
        if fmt not in _DATE_PATTERNS:
            raise ValueError(f"unknown date format {fmt!r}")
        return lambda text: cast_date(text, fmt)
    raise ValueError(f"unknown column type {column_type!r}")
