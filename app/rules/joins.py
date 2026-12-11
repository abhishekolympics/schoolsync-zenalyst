"""Deciding whether a join is safe, from numbers measured on the data (never from column names)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SAFE_MATCH_RATE = 0.95


@dataclass(frozen=True, slots=True)
class JoinStats:
    left_rows: int
    right_rows: int
    left_unique: bool
    right_unique: bool
    left_non_empty: int  # left rows with a value
    left_matched: int  # of those, rows that find at least one right row
    double_counts: bool  # some left row matches more than one right row


def join_kind(left_unique: bool, right_unique: bool) -> str:
    if left_unique and right_unique:
        return "one_to_one"
    if right_unique:
        return "many_to_one"
    if left_unique:
        return "one_to_many"
    return "many_to_many"


def assess_join(s: JoinStats) -> dict[str, Any]:
    match_rate = s.left_matched / s.left_non_empty if s.left_non_empty else 0.0
    # A join that would count rows twice is never safe, however well it matches.
    safe = not s.double_counts and match_rate >= SAFE_MATCH_RATE
    return {
        "left_rows": s.left_rows,
        "right_rows": s.right_rows,
        "left_unique": s.left_unique,
        "right_unique": s.right_unique,
        "match_rate": match_rate,
        "kind": join_kind(s.left_unique, s.right_unique),
        "double_counts": s.double_counts,
        "decision": "safe" if safe else "unsafe",
    }
