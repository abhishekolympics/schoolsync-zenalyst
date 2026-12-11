"""Datasets, saved versions, suggestions and the activation log.

Every function takes the school group explicitly (from the Tenant dependency) and puts it in the WHERE
clause, so a query can't reach another group's rows by accident.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.rules.model import Column, design_hash


@dataclass(frozen=True, slots=True)
class SavedVersion:
    dataset: str
    version: int
    columns: list[Column]
    change_type: str
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {"dataset": self.dataset, "version": self.version, "change_type": self.change_type,
                "columns": [c.to_dict() for c in self.columns], "created_at": self.created_at.isoformat()}


def _version(row: dict[str, Any]) -> SavedVersion:
    return SavedVersion(row["dataset"], row["version"], [Column.from_dict(c) for c in row["columns"]],
                        row["change_type"], row["created_at"])


# -- datasets -------------------------------------------------------------------------------------------

def lock_dataset(conn: psycopg.Connection, tenant: str, dataset: str) -> int | None:
    """Create the dataset row if needed and lock it for this transaction. Returns the active version.

    Taken before numbering a version, swapping a build or activating, so those never race each other.
    Plain readers don't take this lock and are never blocked by it.
    """
    conn.execute("INSERT INTO datasets (tenant_id, dataset) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                 (tenant, dataset))
    return conn.execute("SELECT active_version FROM datasets WHERE tenant_id = %s AND dataset = %s FOR UPDATE",
                        (tenant, dataset)).fetchone()[0]


def active_version(conn: psycopg.Connection, tenant: str, dataset: str) -> int | None:
    row = conn.execute("SELECT active_version FROM datasets WHERE tenant_id = %s AND dataset = %s",
                       (tenant, dataset)).fetchone()
    return row[0] if row else None


def set_active_version(conn: psycopg.Connection, tenant: str, dataset: str, kind: str,
                       from_version: int | None, to_version: int) -> None:
    conn.execute("UPDATE datasets SET active_version = %s WHERE tenant_id = %s AND dataset = %s",
                 (to_version, tenant, dataset))
    conn.execute("INSERT INTO activations (tenant_id, dataset, kind, from_version, to_version) "
                 "VALUES (%s, %s, %s, %s, %s)", (tenant, dataset, kind, from_version, to_version))


def activation_stack(conn: psycopg.Connection, tenant: str, dataset: str) -> list[int]:
    """Versions in the order they became active, with rolled-back activations popped off.

    The last item is the active version; the one before it is what a rollback returns to.
    """
    stack: list[int] = []
    for kind, to_version in conn.execute(
            "SELECT kind, to_version FROM activations WHERE tenant_id = %s AND dataset = %s ORDER BY id",
            (tenant, dataset)):
        if kind == "activate":
            stack.append(to_version)
        elif stack:
            stack.pop()
    return stack


# -- versions -------------------------------------------------------------------------------------------

def latest_version(conn: psycopg.Connection, tenant: str, dataset: str) -> SavedVersion | None:
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute("SELECT * FROM schema_versions WHERE tenant_id = %s AND dataset = %s "
                          "ORDER BY version DESC LIMIT 1", (tenant, dataset)).fetchone()
    return _version(row) if row else None


def get_version(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> SavedVersion | None:
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute("SELECT * FROM schema_versions WHERE tenant_id = %s AND dataset = %s AND version = %s",
                          (tenant, dataset, version)).fetchone()
    return _version(row) if row else None


def list_versions(conn: psycopg.Connection, tenant: str, dataset: str) -> list[dict[str, Any]]:
    return [{"version": v, "change_type": ct, "created_at": at.isoformat()} for v, ct, at in conn.execute(
        "SELECT version, change_type, created_at FROM schema_versions WHERE tenant_id = %s AND dataset = %s "
        "ORDER BY version", (tenant, dataset))]


def save_version(conn: psycopg.Connection, tenant: str, dataset: str, columns: list[Column],
                 change_type: str, suggestion_id: uuid.UUID, approved_by: str | None) -> int:
    """Save the design as the next version, or return the latest version if the design is identical.

    Call inside a transaction that already holds lock_dataset(), so two saves can't take the same number.
    """
    digest = design_hash(columns)
    latest = conn.execute("SELECT version, design_hash FROM schema_versions WHERE tenant_id = %s AND dataset = %s "
                          "ORDER BY version DESC LIMIT 1", (tenant, dataset)).fetchone()
    if latest and latest[1] == digest:
        return latest[0]
    number = (latest[0] if latest else 0) + 1
    conn.execute(
        "INSERT INTO schema_versions (tenant_id, dataset, version, columns, design_hash, change_type, "
        "suggestion_id, approved_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (tenant, dataset, number, Jsonb([c.to_dict() for c in columns]), digest, change_type, suggestion_id,
         approved_by))
    return number


# -- suggestions ----------------------------------------------------------------------------------------

@dataclass(slots=True)
class StoredSuggestion:
    id: uuid.UUID
    dataset: str
    columns: list[Column]
    decision: str
    version: int | None
    change_type: str | None
    checks: list[dict[str, Any]]

    def to_result(self) -> dict[str, Any]:
        return {"suggestion_id": str(self.id), "dataset": self.dataset, "decision": self.decision,
                "version": self.version, "change_type": self.change_type, "checks": self.checks}


def insert_suggestion(conn: psycopg.Connection, tenant: str, s: StoredSuggestion,
                      submitted: list[dict[str, Any]], approved_by: str | None = None) -> None:
    conn.execute(
        "INSERT INTO suggestions (id, tenant_id, dataset, submitted, columns, decision, version, change_type, "
        "checks, approved_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (s.id, tenant, s.dataset, Jsonb(submitted), Jsonb([c.to_dict() for c in s.columns]), s.decision,
         s.version, s.change_type, Jsonb(s.checks), approved_by))


def update_suggestion(conn: psycopg.Connection, tenant: str, s: StoredSuggestion, approved_by: str | None) -> None:
    conn.execute(
        "UPDATE suggestions SET columns = %s, decision = %s, version = %s, change_type = %s, checks = %s, "
        "approved_by = %s, updated_at = now() WHERE id = %s AND tenant_id = %s",
        (Jsonb([c.to_dict() for c in s.columns]), s.decision, s.version, s.change_type, Jsonb(s.checks),
         approved_by, s.id, tenant))


def get_suggestion(conn: psycopg.Connection, tenant: str, suggestion_id: uuid.UUID,
                   for_update: bool = False) -> StoredSuggestion | None:
    query = ("SELECT id, dataset, columns, decision, version, change_type, checks FROM suggestions "
             "WHERE id = %s AND tenant_id = %s" + (" FOR UPDATE" if for_update else ""))
    row = conn.execute(query, (suggestion_id, tenant)).fetchone()
    if row is None:
        return None
    return StoredSuggestion(row[0], row[1], [Column.from_dict(c) for c in row[2]], row[3], row[4], row[5], row[6])
