"""Checking suggestions, approving them, and saving approved designs as versions."""
from __future__ import annotations

import uuid
from typing import Any

from psycopg_pool import ConnectionPool

from app.db import raw, registry
from app.problems import conflict, not_found, unprocessable
from app.rules.changes import classify_change
from app.rules.checks import CheckResult, blocking_failures, decide, run_checks
from app.rules.design import DesignError, apply_overrides
from app.rules.model import Column
from app.tenancy import Tenant


def _run_checks(pool: ConnectionPool, tenant: Tenant, dataset: str, columns: list[Column]) -> list[CheckResult]:
    # Reads the raw rows outside any lock: a check over 2,50,000 rows takes seconds and must not block saves.
    with pool.connection() as conn:
        return run_checks(columns, raw.read_rows(conn, tenant.id, dataset))


def submit(pool: ConnectionPool, tenant: Tenant, dataset: str, columns: list[Column],
           submitted: list[dict[str, Any]]) -> dict[str, Any]:
    with pool.connection() as conn:
        if not raw.dataset_exists(conn, tenant.id, dataset):
            raise not_found(f"There are no raw rows for dataset {dataset!r} in your school group.")
    checks = _run_checks(pool, tenant, dataset, columns)

    with pool.connection() as conn, conn.transaction():
        registry.lock_dataset(conn, tenant.id, dataset)
        latest = registry.latest_version(conn, tenant.id, dataset)
        change = classify_change(latest.columns if latest else None, columns)
        decision = decide(checks, change.needs_person)
        suggestion_id = uuid.uuid4()
        version = None
        if decision == "approved":  # saved at once; an identical design returns the latest version
            version = registry.save_version(conn, tenant.id, dataset, columns, change.change_type or "other",
                                            suggestion_id, approved_by=None)
        stored = registry.StoredSuggestion(suggestion_id, dataset, columns, decision, version, change.change_type,
                                           [c.to_dict() for c in checks])
        registry.insert_suggestion(conn, tenant.id, stored, submitted)
    return stored.to_result()


def get(pool: ConnectionPool, tenant: Tenant, suggestion_id: str) -> dict[str, Any]:
    with pool.connection() as conn:
        stored = registry.get_suggestion(conn, tenant.id, _parse_id(suggestion_id))
    if stored is None:
        raise not_found("No such suggestion in your school group.")
    return stored.to_result()


def approve(pool: ConnectionPool, tenant: Tenant, suggestion_id: str, overrides: list[dict[str, Any]],
            approved_by: str | None) -> dict[str, Any]:
    sid = _parse_id(suggestion_id)
    with pool.connection() as conn:
        stored = registry.get_suggestion(conn, tenant.id, sid)
    if stored is None:
        raise not_found("No such suggestion in your school group.")
    if stored.decision == "approved":
        raise conflict("already_approved", "Already approved",
                       f"This suggestion was already approved as version {stored.version}.")
    try:
        columns = apply_overrides(stored.columns, overrides)
    except DesignError as e:
        raise unprocessable("invalid_approval", str(e)) from None

    checks = _run_checks(pool, tenant, stored.dataset, columns)
    blocking = blocking_failures(checks)
    if blocking:
        with pool.connection() as conn:
            latest = registry.latest_version(conn, tenant.id, stored.dataset)
        change = classify_change(latest.columns if latest else None, columns)
        result = registry.StoredSuggestion(sid, stored.dataset, columns, decide(checks, change.needs_person), None,
                                           change.change_type, [c.to_dict() for c in checks]).to_result()
        failing = ", ".join(f"{c.check}" + (f" on {c.column!r}" if c.column else "") + f" ({c.failed} failed)"
                            for c in blocking)
        raise conflict("checks_failed", "Data checks still fail",
                       f"Nothing was saved. Fix these before approving: {failing}.", result=result)

    with pool.connection() as conn, conn.transaction():
        current = registry.get_suggestion(conn, tenant.id, sid, for_update=True)
        if current is None or current.decision == "approved":  # a concurrent approval got there first
            raise conflict("already_approved", "Already approved", "This suggestion was already approved.")
        registry.lock_dataset(conn, tenant.id, stored.dataset)
        latest = registry.latest_version(conn, tenant.id, stored.dataset)
        # The approval accepts judgement checks and changes that need a person; data checks passed above.
        change = classify_change(latest.columns if latest else None, columns)
        version = registry.save_version(conn, tenant.id, stored.dataset, columns, change.change_type or "other",
                                        sid, approved_by)
        stored = registry.StoredSuggestion(sid, stored.dataset, columns, "approved", version, change.change_type,
                                           [c.to_dict() for c in checks])
        registry.update_suggestion(conn, tenant.id, stored, approved_by)
    return stored.to_result()


def _parse_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise not_found("No such suggestion in your school group.") from None
