"""The table-design vocabulary shared by every rule: columns, meanings, types and date formats.

Plain dataclasses with no web or database code, so the rules can be tested on their own.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MEANINGS: tuple[str, ...] = (
    "student_id", "student_name", "class", "section", "date_of_birth", "admission_date", "house",
    "class_teacher", "room", "class_strength", "date", "attendance_status", "subject", "exam",
    "exam_date", "marks", "max_marks", "remarks", "other",
)
COLUMN_TYPES: tuple[str, ...] = ("text", "integer", "decimal", "date", "boolean")
NUMERIC_TYPES = frozenset({"integer", "decimal"})
DATE_FORMATS: tuple[str, ...] = (
    "DD/MM/YYYY", "MM/DD/YYYY", "DD-MM-YYYY", "MM-DD-YYYY", "YYYY-MM-DD", "DD-Mon-YYYY",
)
# Formats where day and month are both two-digit numbers, so a value can fit both orders.
SWAPPABLE_DATE_FORMATS = frozenset({"DD/MM/YYYY", "MM/DD/YYYY", "DD-MM-YYYY", "MM-DD-YYYY"})


@dataclass(frozen=True, slots=True)
class Column:
    """One column of a suggested or saved table design."""

    source_name: str
    meaning: str
    type: str
    can_be_empty: bool
    part_of_id: bool
    format: str | None = None
    empty_values: tuple[str, ...] = ()
    confidence: float | None = None

    def design_key(self) -> tuple:
        """What makes two designs 'the same'. Confidence is the model's opinion, not part of the design;
        a format only matters for dates; the order of empty values doesn't matter."""
        return (
            self.source_name,
            self.meaning,
            self.type,
            self.format if self.type == "date" else None,
            self.can_be_empty,
            self.part_of_id,
            tuple(sorted({v.strip() for v in self.empty_values})),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source_name": self.source_name,
            "meaning": self.meaning,
            "type": self.type,
            "can_be_empty": self.can_be_empty,
            "part_of_id": self.part_of_id,
            "empty_values": list(self.empty_values),
        }
        if self.type == "date":
            out["format"] = self.format
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Column:
        return cls(
            source_name=d["source_name"],
            meaning=d["meaning"],
            type=d["type"],
            can_be_empty=d["can_be_empty"],
            part_of_id=d["part_of_id"],
            format=d.get("format") if d["type"] == "date" else None,
            empty_values=tuple(d.get("empty_values") or ()),
            confidence=d.get("confidence"),
        )


@dataclass(frozen=True, slots=True)
class RawRow:
    """A raw row as the school sent it, with where it came from."""

    source_file: str
    source_row: int
    data: dict[str, Any] = field(default_factory=dict)


def id_columns(columns: list[Column] | tuple[Column, ...]) -> list[Column]:
    return [c for c in columns if c.part_of_id]


def design_hash(columns: list[Column] | tuple[Column, ...]) -> str:
    """A stable fingerprint of a design: the same columns in any order hash the same."""
    import hashlib
    import json

    keys = sorted(c.design_key() for c in columns)
    return hashlib.sha256(json.dumps(keys, separators=(",", ":")).encode()).hexdigest()
