"""Every check rule, with the cases that should pass and the cases that should fail.

Each wrong suggestion in suggestions/term_1 has a test here built from the same shape of data.
"""
import pytest

from app.rules.checks import blocking_failures, decide, run_checks
from app.rules.model import Column, RawRow


def col(name, meaning="other", typ="text", empty=False, pid=False, fmt=None, empty_values=()):
    return Column(name, meaning, typ, empty, pid, fmt, tuple(empty_values))


def rows(*dicts, file="f.csv"):
    return [RawRow(file, i, d) for i, d in enumerate(dicts, 1)]


def get(results, check, column=None):
    found = [r for r in results if r.check == check and r.column == column]
    assert len(found) <= 1
    return found[0] if found else None


def test_leading_zero_id_typed_as_number_needs_review():
    res = run_checks([col("Roll_No", "student_id", "integer", pid=True)],
                     rows({"Roll_No": "000123"}, {"Roll_No": "000124"}, {"Roll_No": "125"}))
    zeros = get(res, "leading_zeros", "Roll_No")
    assert (zeros.passed, zeros.checked, zeros.failed) == (False, 3, 2)
    assert zeros.sample_rows == [("f.csv", 1), ("f.csv", 2)]
    assert get(res, "type_cast", "Roll_No").passed  # it converts: the damage is silent, which is why it's flagged
    assert decide(res, False) == "needs_review"
    assert blocking_failures(res) == []  # a person may accept it


def test_cast_failures_at_exactly_one_in_a_thousand_pass():
    data = [{"M": "x" if i == 1 else str(i)} for i in range(1000)]
    cast = get(run_checks([col("M", "marks", "integer")], rows(*data)), "type_cast", "M")
    assert (cast.passed, cast.checked, cast.failed, cast.failure_rate) == (True, 1000, 1, 0.001)


def test_cast_failures_above_the_limit_fail_with_numbers_and_rows():
    data = [{"Marks": "AB" if i % 125 == 0 else "50"} for i in range(1000)]  # 8 in 1,000 = 0.8%
    res = run_checks([col("Marks", "marks", "integer", empty=True)], rows(*data))
    cast = get(res, "type_cast", "Marks")
    assert (cast.passed, cast.checked, cast.failed) == (False, 1000, 8)
    assert cast.failure_rate == pytest.approx(0.008)
    assert cast.sample_rows[0] == ("f.csv", 1)
    assert decide(res, False) == "needs_review" and cast in blocking_failures(res)


def test_values_that_mean_empty_are_not_cast():
    data = [{"Marks": "AB"}, {"Marks": " 78 "}, {"Marks": ""}]
    cast = get(run_checks([col("Marks", "marks", "integer", empty=True, empty_values=["AB"])], rows(*data)),
               "type_cast", "Marks")
    assert (cast.passed, cast.checked, cast.failed) == (True, 1, 0)


def test_date_format_that_fits_most_rows_reports_the_rest():
    data = [{"Date": "15/06/2026"}] * 1999 + [{"Date": "2026-06-16"}]
    res = run_checks([col("Date", "date", "date", fmt="DD/MM/YYYY")], rows(*data))
    cast = get(res, "type_cast", "Date")
    assert (cast.passed, cast.failed, cast.checked) == (True, 1, 2000)
    assert cast.sample_rows == [("f.csv", 2000)]


def test_dates_all_on_or_before_the_12th_are_ambiguous():
    data = [{"D": "06/07/2026"}, {"D": "10/10/2026"}, {"D": "bad"}]
    res = run_checks([col("D", "exam_date", "date", fmt="DD/MM/YYYY")], rows(*data))
    amb = get(res, "date_ambiguous", "D")
    assert (amb.passed, amb.checked, amb.failed) == (False, 2, 2)
    assert decide(res, False) == "needs_review"
    assert get(res, "type_cast", "D").failed == 1


def test_one_unambiguous_date_settles_the_order():
    res = run_checks([col("D", "date", "date", fmt="DD/MM/YYYY")], rows({"D": "06/07/2026"}, {"D": "25/07/2026"}))
    amb = get(res, "date_ambiguous", "D")
    assert (amb.passed, amb.checked, amb.failed) == (True, 2, 1)


def test_unambiguous_formats_have_no_ambiguity_check():
    res = run_checks([col("D", "date", "date", fmt="YYYY-MM-DD")], rows({"D": "2026-07-06"}))
    assert get(res, "date_ambiguous", "D") is None


def test_column_that_cannot_be_empty():
    data = [{"S": "78"}, {"S": "  "}, {}, {"S": None}]
    ne = get(run_checks([col("S", "marks", "integer")], rows(*data)), "not_empty", "S")
    assert (ne.passed, ne.checked, ne.failed) == (False, 4, 3)
    assert ne.sample_rows == [("f.csv", 2), ("f.csv", 3), ("f.csv", 4)]


def test_repeated_id_is_counted_once_per_repeat_with_the_later_row():
    data = [{"R": "1"}, {"R": "2"}, {"R": " 1 "}, {"R": "1"}]
    res = run_checks([col("R", "student_id", pid=True)], rows(*data))
    uniq = get(res, "id_unique")
    assert (uniq.passed, uniq.checked, uniq.failed) == (False, 4, 2)
    assert uniq.sample_rows == [("f.csv", 3), ("f.csv", 4)]


def test_an_id_that_repeats_alone_is_unique_with_more_columns():
    data = [{"R": "1", "S": "Maths"}, {"R": "1", "S": "Hindi"}]
    one = run_checks([col("R", "student_id", pid=True), col("S", "subject")], rows(*data))
    two = run_checks([col("R", "student_id", pid=True), col("S", "subject", pid=True)], rows(*data))
    assert not get(one, "id_unique").passed and get(two, "id_unique").passed


def test_rows_with_an_empty_id_are_counted_by_id_not_empty_only():
    data = [{"R": "1"}, {"R": ""}, {"R": ""}]
    res = run_checks([col("R", "student_id", pid=True, empty=True)], rows(*data))
    assert (get(res, "id_not_empty").failed, get(res, "id_unique").checked, get(res, "id_unique").failed) == (2, 1, 0)


def test_no_id_columns():
    res = run_checks([col("A")], rows({"A": "x"}))
    assert not get(res, "id_present").passed
    assert get(res, "id_unique") is None and get(res, "id_not_empty") is None
    assert decide(res, False) == "needs_review"


def test_missing_column_is_rejected():
    res = run_checks([col("Nope", pid=True), col("A", "student_name")], rows({"A": "x"}))
    exists = get(res, "column_exists", "Nope")
    assert (exists.passed, exists.checked, exists.failed) == (False, 1, 1)
    assert decide(res, False) == "rejected"


def test_checks_come_in_contract_order():
    cols = [col("A", "marks", "integer", pid=True), col("B", "date", "date", fmt="DD/MM/YYYY")]
    order = [(r.check, r.column) for r in run_checks(cols, rows({"A": "1", "B": "13/01/2026"}))]
    assert order == [("column_exists", "A"), ("type_cast", "A"), ("leading_zeros", "A"), ("not_empty", "A"),
                     ("column_exists", "B"), ("type_cast", "B"), ("date_ambiguous", "B"), ("not_empty", "B"),
                     ("id_present", None), ("id_not_empty", None), ("id_unique", None)]


def test_samples_stop_at_ten_but_counts_do_not():
    data = [{"S": ""}] * 25
    ne = get(run_checks([col("S")], rows(*data)), "not_empty", "S")
    assert ne.failed == 25 and len(ne.sample_rows) == 10


def test_a_good_suggestion_is_approved_unless_the_change_needs_a_person():
    res = run_checks([col("R", "student_id", pid=True)], rows({"R": "1"}, {"R": "2"}))
    assert decide(res, False) == "approved"
    assert decide(res, True) == "needs_review"


def test_no_rows_at_all_means_nothing_fails_except_existence():
    res = run_checks([col("R", "student_id", "integer", pid=True)], [])
    assert get(res, "type_cast", "R").failure_rate == 0.0
    assert decide(res, False) == "rejected"
