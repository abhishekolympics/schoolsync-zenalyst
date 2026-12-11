import pytest

from app.rules.changes import classify_change
from app.rules.design import DesignError, apply_overrides, validate_design
from app.rules.model import Column, design_hash


def col(name, meaning, typ="text", empty=False, pid=False, **kw):
    return Column(name, meaning, typ, empty, pid, **kw)


BASE = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]


def test_first_version():
    assert classify_change(None, BASE).change_type == "first_version"


def test_identical_design_is_no_change_even_reordered_or_with_new_confidence():
    again = [col("Marks", "marks", "integer", empty=True, confidence=0.1), col("Code", "student_id", pid=True)]
    assert classify_change(BASE, again).change_type is None
    assert design_hash(BASE) == design_hash(again)


def test_column_added():
    ch = classify_change(BASE, [*BASE, col("House", "house", empty=True)])
    assert (ch.change_type, ch.needs_person) == ("column_added", False)


def test_adding_a_column_to_the_id_needs_a_person():
    ch = classify_change(BASE, [*BASE, col("Exam", "exam", pid=True)])
    assert (ch.change_type, ch.needs_person) == ("column_added", True)


def test_removing_an_optional_column_is_fine_but_a_required_one_needs_a_person():
    optional = classify_change([*BASE, col("House", "house", empty=True)], BASE)
    required = classify_change([*BASE, col("DOB", "date_of_birth", "date", format="DD-MM-YYYY")], BASE)
    assert (optional.change_type, optional.needs_person) == ("column_removed", False)
    assert (required.change_type, required.needs_person) == ("column_removed", True)


def test_rename_keeps_meaning_and_type_and_keeps_the_id():
    renamed = [col("Admission No", "student_id", pid=True), BASE[1]]
    ch = classify_change(BASE, renamed)
    assert (ch.change_type, ch.needs_person) == ("column_renamed", False)


def test_remove_one_add_one_with_another_meaning_is_other():
    ch = classify_change(BASE, [BASE[0], col("Score", "max_marks", "integer", empty=True)])
    assert (ch.change_type, ch.needs_person) == ("other", True)


def test_integer_to_decimal_is_widening():
    ch = classify_change(BASE, [BASE[0], col("Marks", "marks", "decimal", empty=True)])
    assert (ch.change_type, ch.needs_person) == ("type_widened", False)


def test_widening_plus_any_other_field_change_is_other():
    ch = classify_change(BASE, [BASE[0], col("Marks", "marks", "decimal", empty=False)])
    assert ch.change_type == "other" and ch.needs_person


def test_narrowing_is_other():
    wide = [BASE[0], col("Marks", "marks", "decimal", empty=True)]
    assert classify_change(wide, BASE).change_type == "other"


def test_changing_the_id_columns_needs_a_person():
    ch = classify_change(BASE, [col("Code", "student_id"), col("Marks", "marks", "integer", empty=True, pid=True)])
    assert ch.change_type == "other" and ch.needs_person
    assert any("ID columns" in r for r in ch.reasons)


def test_validate_design_rules():
    with pytest.raises(DesignError, match="format"):
        validate_design([col("D", "date", "date")])
    with pytest.raises(DesignError, match="named"):
        validate_design([col("A", "subject"), col("A", "exam")])
    with pytest.raises(DesignError, match="meaning"):
        validate_design([col("A", "subject"), col("B", "subject")])
    validate_design([col("D", "date", "date", format="DD/MM/YYYY")])


def test_overrides_change_only_given_fields():
    merged = apply_overrides(BASE, [{"source_name": "Marks", "empty_values": ["AB"]},
                                    {"source_name": "Code", "type": "text"}])
    assert merged[1] == col("Marks", "marks", "integer", empty=True, empty_values=("AB",))
    assert merged[0] == BASE[0]


def test_overrides_are_validated():
    with pytest.raises(DesignError, match="not in this suggestion"):
        apply_overrides(BASE, [{"source_name": "Nope", "type": "text"}])
    with pytest.raises(DesignError, match="format"):
        apply_overrides(BASE, [{"source_name": "Marks", "type": "date"}])
    with pytest.raises(DesignError, match="meaning"):
        apply_overrides(BASE, [{"source_name": "Marks", "meaning": "student_id"}])
