"""Checking an AI suggestion against the real rows.

run_checks() makes one pass over the rows (which must arrive in source_file, source_row order) and
returns every check with its numbers. decide() turns the checks into approved / needs_review / rejected.
No database here: rows are any iterable of RawRow, so every rule is unit-tested with plain lists.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.rules.casting import INVALID, caster_for, has_leading_zero, is_day_month_swappable, to_text
from app.rules.model import NUMERIC_TYPES, SWAPPABLE_DATE_FORMATS, Column, RawRow

CAST_FAILURE_LIMIT = 0.001  # a column passes if at most 1 in 1,000 non-empty values fail to convert
SAMPLE_LIMIT = 10

# Checks a person can't wave through: the approval endpoint refuses while any of these fail.
DATA_CHECKS = frozenset({"column_exists", "type_cast", "not_empty", "id_present", "id_not_empty", "id_unique"})
# Checks that need a person's judgement: an approval accepts them.
JUDGEMENT_CHECKS = frozenset({"leading_zeros", "date_ambiguous"})

_MISSING = object()


@dataclass(slots=True)
class CheckResult:
    check: str
    column: str | None
    passed: bool
    checked: int
    failed: int
    sample_rows: list[tuple[str, int]] = field(default_factory=list)

    @property
    def failure_rate(self) -> float:
        return self.failed / self.checked if self.checked else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "column": self.column,
            "passed": self.passed,
            "checked": self.checked,
            "failed": self.failed,
            "failure_rate": self.failure_rate,
            "sample_rows": [{"source_file": f, "source_row": r} for f, r in self.sample_rows],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CheckResult:
        return cls(d["check"], d["column"], d["passed"], d["checked"], d["failed"],
                   [(s["source_file"], s["source_row"]) for s in d["sample_rows"]])


class _Tally:
    """Counts failing rows and remembers the first few (rows arrive lowest first)."""

    __slots__ = ("failed", "samples")

    def __init__(self) -> None:
        self.failed = 0
        self.samples: list[tuple[str, int]] = []

    def hit(self, row: RawRow) -> None:
        self.failed += 1
        if len(self.samples) < SAMPLE_LIMIT:
            self.samples.append((row.source_file, row.source_row))


class _ColumnState:
    __slots__ = ("col", "empty_values", "cast", "check_zeros", "check_swap", "check_not_empty",
                 "exists", "non_empty", "cast_fail", "zeros", "dates_ok", "ambiguous", "empty")

    def __init__(self, col: Column) -> None:
        self.col = col
        self.empty_values = frozenset(v.strip() for v in col.empty_values)
        self.cast = caster_for(col.type, col.format)
        self.check_zeros = col.type in NUMERIC_TYPES
        self.check_swap = col.type == "date" and col.format in SWAPPABLE_DATE_FORMATS
        self.check_not_empty = not col.can_be_empty
        self.exists = False
        self.non_empty = 0
        self.cast_fail = _Tally()
        self.zeros = _Tally()
        self.dates_ok = 0
        self.ambiguous = _Tally()
        self.empty = _Tally()


def run_checks(columns: Sequence[Column], rows: Iterable[RawRow]) -> list[CheckResult]:
    states = [_ColumnState(c) for c in columns]
    id_positions = [i for i, c in enumerate(columns) if c.part_of_id]
    has_id = bool(id_positions)
    n_rows = 0
    id_full = 0
    id_empty = _Tally()
    id_repeat = _Tally()
    seen_ids: set[tuple[str, ...]] = set()

    for row in rows:
        n_rows += 1
        data = row.data
        id_parts: list[str] = []
        id_blank = False
        for st in states:
            raw = data.get(st.col.source_name, _MISSING)
            if raw is _MISSING:
                text = None
            else:
                st.exists = True
                text = to_text(raw)
            if not text or text in st.empty_values:  # missing, blank, or a value that means empty
                if st.check_not_empty:
                    st.empty.hit(row)
                if st.col.part_of_id:
                    id_blank = True
                continue
            st.non_empty += 1
            if st.cast is not None:
                if st.cast(text) is INVALID:
                    st.cast_fail.hit(row)
                elif st.check_swap:
                    st.dates_ok += 1
                    if is_day_month_swappable(text, st.col.format):
                        st.ambiguous.hit(row)
            if st.check_zeros and has_leading_zero(text):
                st.zeros.hit(row)
            if st.col.part_of_id:
                id_parts.append(text)
        if has_id:
            if id_blank:
                id_empty.hit(row)
            else:
                id_full += 1
                key = tuple(id_parts)
                if key in seen_ids:
                    id_repeat.hit(row)
                else:
                    seen_ids.add(key)

    results: list[CheckResult] = []
    for st in states:
        name = st.col.source_name
        results.append(CheckResult("column_exists", name, st.exists, 1, 0 if st.exists else 1))
        if st.cast is not None:
            t = st.cast_fail
            rate = t.failed / st.non_empty if st.non_empty else 0.0
            results.append(CheckResult("type_cast", name, rate <= CAST_FAILURE_LIMIT, st.non_empty, t.failed,
                                       t.samples))
        if st.check_zeros:
            t = st.zeros
            results.append(CheckResult("leading_zeros", name, t.failed == 0, st.non_empty, t.failed, t.samples))
        if st.check_swap:
            t = st.ambiguous
            # Ambiguous only if *every* converting value fits both orders: one 25/06 settles it.
            all_ambiguous = st.dates_ok > 0 and t.failed == st.dates_ok
            results.append(CheckResult("date_ambiguous", name, not all_ambiguous, st.dates_ok, t.failed,
                                       t.samples))
        if st.check_not_empty:
            t = st.empty
            results.append(CheckResult("not_empty", name, t.failed == 0, n_rows, t.failed, t.samples))

    results.append(CheckResult("id_present", None, has_id, 1, 0 if has_id else 1))
    if has_id:
        results.append(CheckResult("id_not_empty", None, id_empty.failed == 0, n_rows, id_empty.failed,
                                   id_empty.samples))
        results.append(CheckResult("id_unique", None, id_repeat.failed == 0, id_full, id_repeat.failed,
                                   id_repeat.samples))
    return results


def decide(checks: Sequence[CheckResult], change_needs_person: bool) -> str:
    """approved, needs_review or rejected, following the order in the API contract."""
    if any(c.check == "column_exists" and not c.passed for c in checks):
        return "rejected"
    if change_needs_person or any(not c.passed for c in checks):
        return "needs_review"
    return "approved"


def blocking_failures(checks: Sequence[CheckResult]) -> list[CheckResult]:
    """Failing checks an approval can't override."""
    return [c for c in checks if not c.passed and c.check in DATA_CHECKS]
