"""Validating a whole design and applying a person's changes to it. Pure functions."""
from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from app.rules.model import DATE_FORMATS, Column

OVERRIDABLE = ("meaning", "type", "format", "can_be_empty", "part_of_id", "empty_values")


class DesignError(ValueError):
    """The design breaks a rule a person must fix (answered with 422)."""


def validate_design(columns: Sequence[Column]) -> None:
    if not columns:
        raise DesignError("a design needs at least one column")
    seen_names: set[str] = set()
    seen_meanings: set[str] = set()
    for c in columns:
        if c.type == "date" and c.format not in DATE_FORMATS:
            raise DesignError(f"column {c.source_name!r} is a date, so it needs a format: one of "
                              f"{', '.join(DATE_FORMATS)}")
        if c.source_name in seen_names:
            raise DesignError(f"two columns are named {c.source_name!r}")
        if c.meaning in seen_meanings:
            raise DesignError(f"two columns have the meaning {c.meaning!r}; each meaning can be used once")
        seen_names.add(c.source_name)
        seen_meanings.add(c.meaning)


def apply_overrides(columns: Sequence[Column], overrides: Sequence[dict[str, Any]]) -> list[Column]:
    """Merge a person's changes into the suggested columns by source_name; only given fields change."""
    by_name = {c.source_name: c for c in columns}
    for o in overrides:
        name = o["source_name"]
        if name not in by_name:
            raise DesignError(f"column {name!r} is not in this suggestion; changes can only edit its columns")
        changes = {k: o[k] for k in OVERRIDABLE if k in o}
        if "empty_values" in changes:
            changes["empty_values"] = tuple(changes["empty_values"] or ())
        by_name[name] = dataclasses.replace(by_name[name], **changes)
    merged = [by_name[c.source_name] for c in columns]
    validate_design(merged)
    return merged
