import datetime as dt
from decimal import Decimal

import pytest

from app.api import pagination
from app.api.schemas import Meaning, SuggestionIn
from app.problems import Problem
from app.rules.convert import RowConverter
from app.rules.joins import JoinStats, assess_join, join_kind
from app.rules.model import MEANINGS, Column
from app.tenancy import TenantRegistry

COLS = [
    Column("Roll_No", "student_id", "text", False, True),
    Column("Date", "date", "date", False, True, "DD/MM/YYYY"),
    Column("Marks", "marks", "decimal", True, False, empty_values=("AB",)),
    Column("Present?", "attendance_status", "boolean", True, False),
]


def test_a_good_row_converts_to_typed_values():
    values, problems = RowConverter(COLS).convert(
        {"Roll_No": " 000123 ", "Date": "15/06/2026", "Marks": "78.5", "Present?": "Y"})
    assert problems == []
    assert values == ["000123", dt.date(2026, 6, 15), Decimal("78.5"), True]


def test_empty_values_become_null_when_allowed():
    values, problems = RowConverter(COLS).convert({"Roll_No": "1", "Date": "15/06/2026", "Marks": "AB"})
    assert problems == [] and values[2:] == [None, None]


def test_every_bad_value_in_a_row_is_reported_with_its_raw_value():
    _, problems = RowConverter(COLS).convert({"Roll_No": "  ", "Date": "2026-06-15", "Marks": "x"})
    assert [(p.column, p.value, p.reason) for p in problems] == [
        ("Roll_No", "  ", "empty_not_allowed"),
        ("Date", "2026-06-15", "cannot_convert"),
        ("Marks", "x", "cannot_convert"),
    ]


def test_missing_required_value_is_reported_as_null():
    _, problems = RowConverter(COLS).convert({"Date": "15/06/2026"})
    assert [(p.column, p.value, p.reason) for p in problems] == [("Roll_No", None, "empty_not_allowed")]


@pytest.mark.parametrize("lu, ru, kind", [
    (True, True, "one_to_one"), (False, True, "many_to_one"), (True, False, "one_to_many"),
    (False, False, "many_to_many"),
])
def test_join_kind(lu, ru, kind):
    assert join_kind(lu, ru) == kind


def test_double_counting_join_is_never_safe_even_with_a_perfect_match():
    out = assess_join(JoinStats(20, 10, False, False, 20, 20, True))
    assert out["match_rate"] == 1.0 and out["decision"] == "unsafe"


def test_safe_needs_95_percent_matches():
    assert assess_join(JoinStats(100, 10, False, True, 100, 95, False))["decision"] == "safe"
    assert assess_join(JoinStats(100, 10, False, True, 100, 94, False))["decision"] == "unsafe"
    assert assess_join(JoinStats(0, 10, True, True, 0, 0, False))["match_rate"] == 0.0


def test_cursor_round_trip_and_tampering():
    token = pagination.encode({"k": "rows", "d": "students", "v": 2, "s": 300})
    assert pagination.decode(token, "rows", "students")["s"] == 300
    for bad in ["not-base64!", pagination.encode({"k": "rows", "d": "other", "v": 2, "s": 1}),
                pagination.encode({"k": "rows", "d": "students", "v": "2", "s": 1}),
                pagination.encode({"k": "rows", "d": "students", "v": 2, "s": -1}),
                pagination.encode(["x"]), token[:-3]]:
        with pytest.raises(Problem) as e:
            pagination.decode(bad, "rows", "students")
        assert e.value.status == 422 and e.value.code == "invalid_cursor"


def test_api_meanings_match_the_rule_vocabulary():
    assert set(Meaning.__args__) == set(MEANINGS)


@pytest.mark.parametrize("bad", [
    {"dataset": "Students", "columns": [{"source_name": "A", "meaning": "other", "type": "text",
                                         "can_be_empty": True, "part_of_id": False}]},
    {"dataset": "s", "columns": []},
    {"dataset": "s", "columns": [{"source_name": "A", "meaning": "other", "type": "text", "can_be_empty": "yes",
                                  "part_of_id": False}]},
    {"dataset": "s", "columns": [{"source_name": "A", "meaning": "other", "type": "number", "can_be_empty": True,
                                  "part_of_id": False}]},
    {"dataset": "s", "columns": [{"source_name": "A", "meaning": "date", "type": "date", "can_be_empty": True,
                                  "part_of_id": False, "format": "DD.MM.YYYY"}]},
    {"dataset": "s", "columns": [{"source_name": "", "meaning": "other", "type": "text", "can_be_empty": True,
                                  "part_of_id": False}]},
])
def test_invalid_suggestions_are_refused(bad):
    with pytest.raises(ValueError):
        SuggestionIn.model_validate(bad)


def test_tenant_registry():
    reg = TenantRegistry({"key-a": "green_valley", "key-b": "sunrise"})
    assert reg.tenant_for_key("key-a") == "green_valley"
    assert reg.tenant_for_key("key-") is None and reg.tenant_for_key(None) is None and reg.tenant_for_key("") is None
    with pytest.raises(ValueError):
        TenantRegistry({"k": "Bad Name; DROP"})
