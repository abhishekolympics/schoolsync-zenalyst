"""What changed between two saved designs, and whether that change needs a person.

Columns are matched by source_name. See ChangeType in openapi.yaml for the exact rules.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.rules.model import Column


@dataclass(frozen=True, slots=True)
class Change:
    change_type: str | None  # None: the designs are identical
    needs_person: bool
    reasons: tuple[str, ...] = ()


def _same_except_type(a: Column, b: Column) -> bool:
    ka, kb = list(a.design_key()), list(b.design_key())
    ka[2] = kb[2] = None  # index 2 is the type
    return ka == kb


def classify_change(old: Sequence[Column] | None, new: Sequence[Column]) -> Change:
    if old is None:
        return Change("first_version", False)

    old_by = {c.source_name: c for c in old}
    new_by = {c.source_name: c for c in new}
    added = [new_by[n] for n in new_by if n not in old_by]
    removed = [old_by[n] for n in old_by if n not in new_by]
    changed = [n for n in new_by if n in old_by and new_by[n].design_key() != old_by[n].design_key()]

    if not added and not removed and not changed:
        return Change(None, False)

    renamed: tuple[Column, Column] | None = None
    if not changed:
        if added and not removed:
            change_type = "column_added"
        elif removed and not added:
            change_type = "column_removed"
        elif (len(added) == 1 and len(removed) == 1
              and added[0].meaning == removed[0].meaning and added[0].type == removed[0].type):
            change_type = "column_renamed"
            renamed = (removed[0], added[0])
        else:
            change_type = "other"
    elif not added and not removed and all(
        old_by[n].type == "integer" and new_by[n].type == "decimal" and _same_except_type(old_by[n], new_by[n])
        for n in changed
    ):
        change_type = "type_widened"
    else:
        change_type = "other"

    reasons: list[str] = []
    if change_type == "other":
        reasons.append("the change is not a simple add, remove, rename or integer-to-decimal widening")
    if renamed is None:
        for c in removed:
            if not c.can_be_empty:
                reasons.append(f"removes column {c.source_name!r}, which can't be empty")
    old_ids = {c.source_name for c in old if c.part_of_id}
    if renamed is not None and renamed[0].source_name in old_ids:
        # A rename of an ID column keeps the ID the same.
        old_ids = (old_ids - {renamed[0].source_name}) | {renamed[1].source_name}
    new_ids = {c.source_name for c in new if c.part_of_id}
    if old_ids != new_ids:
        reasons.append(f"changes the ID columns from {sorted(old_ids)} to {sorted(new_ids)}")
    return Change(change_type, bool(reasons), tuple(reasons))
