"""Request bodies, validated strictly: a wrong type is a 422, never silently coerced ("yes" is not a bool)."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.rules.design import DesignError, validate_design
from app.rules.model import Column

Meaning = Literal[
    "student_id", "student_name", "class", "section", "date_of_birth", "admission_date", "house",
    "class_teacher", "room", "class_strength", "date", "attendance_status", "subject", "exam",
    "exam_date", "marks", "max_marks", "remarks", "other",
]
ColumnType = Literal["text", "integer", "decimal", "date", "boolean"]
DatasetName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
SourceName = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class ColumnIn(_Strict):
    source_name: SourceName
    meaning: Meaning
    type: ColumnType
    format: str | None = None
    can_be_empty: bool
    part_of_id: bool
    empty_values: list[str] = Field(default_factory=list)
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None

    def to_column(self) -> Column:
        return Column(self.source_name, self.meaning, self.type, self.can_be_empty, self.part_of_id,
                      self.format if self.type == "date" else None, tuple(self.empty_values), self.confidence)


class SuggestionIn(_Strict):
    tenant_id: str | None = None
    dataset: DatasetName
    columns: Annotated[list[ColumnIn], Field(min_length=1)]

    @model_validator(mode="after")
    def _valid_design(self) -> SuggestionIn:
        try:
            validate_design([c.to_column() for c in self.columns])
        except DesignError as e:
            raise ValueError(str(e)) from None
        return self


class ColumnChange(_Strict):
    source_name: SourceName
    meaning: Meaning | None = None
    type: ColumnType | None = None
    format: str | None = None
    can_be_empty: bool | None = None
    part_of_id: bool | None = None
    empty_values: list[str] | None = None

    @model_validator(mode="after")
    def _no_nulls(self) -> ColumnChange:
        for name in self.model_fields_set - {"source_name", "format"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} can't be null; leave it out to keep the suggested value")
        return self

    def changes(self) -> dict:
        return self.model_dump(exclude_unset=True)


class ApprovalIn(_Strict):
    approved_by: Annotated[str, StringConstraints(max_length=200)] | None = None
    columns: list[ColumnChange] = Field(default_factory=list)


class BuildIn(_Strict):
    version: Annotated[int, Field(ge=1)]


class JoinSideIn(_Strict):
    dataset: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    column: Meaning
    version: Annotated[int, Field(ge=1)] | None = None


class JoinIn(_Strict):
    left: JoinSideIn
    right: JoinSideIn
