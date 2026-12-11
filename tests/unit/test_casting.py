import datetime as dt
from decimal import Decimal

import pytest

from app.rules.casting import (
    INT64_MAX,
    INVALID,
    cast_boolean,
    cast_date,
    cast_decimal,
    cast_integer,
    caster_for,
    has_leading_zero,
    is_day_month_swappable,
    to_text,
)


@pytest.mark.parametrize("raw, expected", [
    (None, None), ("  78 ", "78"), ("\t\n", ""), (5, "5"), (True, "true"), ({"a": 1}, '{"a": 1}'),
])
def test_to_text_trims_and_normalises(raw, expected):
    assert to_text(raw) == expected


@pytest.mark.parametrize("text, expected", [
    ("-12", -12), ("+7", 7), ("0078", 78), ("0", 0), (str(INT64_MAX), INT64_MAX),
])
def test_integer_accepts_sign_and_digits(text, expected):
    assert cast_integer(text) == expected


@pytest.mark.parametrize("text", ["78.5", "1,000", "AB", "", "1e3", "--1", "١٢٣", str(INT64_MAX + 1), "7 8"])
def test_integer_rejects_everything_else(text):
    assert cast_integer(text) is INVALID


@pytest.mark.parametrize("text, expected", [
    ("78.5", Decimal("78.5")), (".5", Decimal("0.5")), ("100", Decimal("100")), ("-0.25", Decimal("-0.25")),
])
def test_decimal_accepts_optional_fraction(text, expected):
    assert cast_decimal(text) == expected


@pytest.mark.parametrize("text", ["AB", "1.2.3", "5.", ".", "1,5", "NaN", "Infinity", "1e5"])
def test_decimal_rejects_everything_else(text):
    assert cast_decimal(text) is INVALID


@pytest.mark.parametrize("text, expected", [
    ("Y", True), ("yes", True), ("TRUE", True), ("t", True), ("1", True),
    ("n", False), ("No", False), ("false", False), ("F", False), ("0", False),
])
def test_boolean_words(text, expected):
    assert cast_boolean(text) is expected


@pytest.mark.parametrize("text", ["P", "maybe", "2", "yess", ""])
def test_boolean_rejects_other_words(text):
    assert cast_boolean(text) is INVALID


@pytest.mark.parametrize("fmt, text, expected", [
    ("DD/MM/YYYY", "15/06/2026", dt.date(2026, 6, 15)),
    ("MM/DD/YYYY", "06/15/2026", dt.date(2026, 6, 15)),
    ("DD-MM-YYYY", "15-06-2026", dt.date(2026, 6, 15)),
    ("MM-DD-YYYY", "06-15-2026", dt.date(2026, 6, 15)),
    ("YYYY-MM-DD", "2026-06-15", dt.date(2026, 6, 15)),
    ("DD-Mon-YYYY", "05-Jul-2026", dt.date(2026, 7, 5)),
    ("DD-Mon-YYYY", "05-jul-2026", dt.date(2026, 7, 5)),
    ("DD/MM/YYYY", "29/02/2028", dt.date(2028, 2, 29)),
])
def test_dates_in_each_format(fmt, text, expected):
    assert cast_date(text, fmt) == expected


@pytest.mark.parametrize("fmt, text", [
    ("DD/MM/YYYY", "2026-06-16"),   # right date, wrong format (the Green Valley attendance case)
    ("DD/MM/YYYY", "31/02/2026"),   # not a real date
    ("DD/MM/YYYY", "29/02/2026"),   # not a leap year
    ("DD/MM/YYYY", "15/13/2026"),
    ("DD/MM/YYYY", "5/6/2026"),     # must match the format exactly
    ("DD/MM/YYYY", "15-06-2026"),
    ("YYYY-MM-DD", "0000-01-01"),
    ("DD-Mon-YYYY", "05-Jly-2026"),
    ("MM/DD/YYYY", "15/06/2026"),
])
def test_dates_that_do_not_convert(fmt, text):
    assert cast_date(text, fmt) is INVALID


def test_day_month_swap_detection():
    assert is_day_month_swappable("05/07/2026", "DD/MM/YYYY")
    assert is_day_month_swappable("07/07/2026", "DD/MM/YYYY")
    assert not is_day_month_swappable("25/06/2026", "DD/MM/YYYY")
    assert not is_day_month_swappable("2026-05-07", "YYYY-MM-DD")  # unambiguous format


@pytest.mark.parametrize("text, expected", [
    ("000123", True), ("07.5", True), ("-007", True), ("0", False), ("0.5", False), ("10", False), ("-0", False),
])
def test_leading_zeros(text, expected):
    assert has_leading_zero(text) is expected


def test_caster_for_text_is_none_and_unknown_types_fail():
    assert caster_for("text") is None
    with pytest.raises(ValueError):
        caster_for("number")
    with pytest.raises(ValueError):
        caster_for("date", "DD.MM.YYYY")
