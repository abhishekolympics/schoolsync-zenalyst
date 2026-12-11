"""Converting one raw row into a clean, typed row for a build.

Uses the same casting functions as the checks. A row is rejected when any value fails to convert,
or when a column that can't be empty (or an ID column) is empty; every such value is reported.
Repeated IDs are found afterwards, in SQL, over the whole table (see app/db/clean.py).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.rules.casting import INVALID, caster_for, to_text
from app.rules.model import Column

CANNOT_CONVERT = "cannot_convert"
EMPTY_NOT_ALLOWED = "empty_not_allowed"
DUPLICATE_ID = "duplicate_id"


@dataclass(frozen=True, slots=True)
class Rejection:
    column: str | None
    value: str | None  # the value exactly as received; None when it was missing
    reason: str


def _as_received(raw: Any) -> str | None:
    if raw is None or isinstance(raw, str):
        return raw
    return to_text(raw)


class RowConverter:
    """Built once per build from a saved version, then applied to every raw row."""

    __slots__ = ("_plan",)

    def __init__(self, columns: Sequence[Column]) -> None:
        self._plan = [
            (c.source_name, caster_for(c.type, c.format), frozenset(v.strip() for v in c.empty_values),
             (not c.can_be_empty) or c.part_of_id)
            for c in columns
        ]

    def convert(self, data: dict[str, Any]) -> tuple[list[Any], list[Rejection]]:
        values: list[Any] = []
        rejections: list[Rejection] = []
        for name, cast, empty_values, required in self._plan:
            raw = data.get(name)
            text = to_text(raw)
            if not text or text in empty_values:
                if required:
                    rejections.append(Rejection(name, _as_received(raw), EMPTY_NOT_ALLOWED))
                values.append(None)
                continue
            if cast is None:
                values.append(text)
                continue
            value = cast(text)
            if value is INVALID:
                rejections.append(Rejection(name, _as_received(raw), CANNOT_CONVERT))
                values.append(None)
            else:
                values.append(value)
        return values, rejections
