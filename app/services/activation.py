"""(Bonus) Switching which version readers see, without downtime.

Activation builds the version first if it has no build or new raw rows arrived since its build, while
readers carry on with the old version. Then one short transaction checks the new build against the active
one and flips the pointer (and the dashboard view). A refused activation changes nothing.
"""
from __future__ import annotations

from typing import Any

from psycopg_pool import ConnectionPool

from app.db import builds, clean, raw, registry
from app.problems import conflict, not_found
from app.services.builder import run_build
from app.tenancy import Tenant


def activate(pool: ConnectionPool, tenant: Tenant, dataset: str, version: int,
             request_id: str | None) -> dict[str, Any]:
    with pool.connection() as conn:
        saved = registry.get_version(conn, tenant.id, dataset, version)
        if saved is None:
            raise not_found(f"Dataset {dataset!r} has no version {version} in your school group.")
        if registry.active_version(conn, tenant.id, dataset) == version:
            return {"dataset": dataset, "active_version": version}
        current = builds.current_build(conn, tenant.id, dataset, version)
        fresh = current is not None and (current.raw_count, current.raw_max_id) == raw.watermark(
            conn, tenant.id, dataset)
        job = None if fresh else builds.create_job(conn, tenant.id, dataset, version, request_id, status="running")

    if job is not None and not run_build(pool, job):  # the long part, outside any lock
        raise conflict("build_failed", "Activation stopped",
                       f"Building version {version} failed (job {job.job_id}); readers still see the old version.")

    with pool.connection() as conn, conn.transaction():
        active = registry.lock_dataset(conn, tenant.id, dataset)
        if active == version:
            return {"dataset": dataset, "active_version": version}
        new = builds.current_build(conn, tenant.id, dataset, version, lock="share")
        if new is None:
            raise conflict("not_built", "Not built yet", f"Version {version} has no completed build.")
        if active is not None:
            old = builds.current_build(conn, tenant.id, dataset, active, lock="share")
            old_saved = registry.get_version(conn, tenant.id, dataset, active)
            if old is not None and old_saved is not None:
                diff = clean.compare_builds(conn, old.build_id, old_saved.columns, new.build_id, saved.columns)
                if diff["rows_lost"] or diff["totals_changed"]:
                    parts = []
                    if diff["rows_lost"]:
                        parts.append(f"{diff['rows_lost']} rows loaded by version {active} would be rejected")
                    if diff["totals_changed"]:
                        parts.append(f"totals would change for {', '.join(diff['totals_changed'])}")
                    raise conflict("activation_refused", "Activation refused",
                                   f"Version {active} stays active: {'; '.join(parts)}.", **diff)
        registry.set_active_version(conn, tenant.id, dataset, "activate", active, version)
        clean.point_view(conn, tenant.id, dataset, new.build_id, saved.columns)
    return {"dataset": dataset, "active_version": version}


def rollback(pool: ConnectionPool, tenant: Tenant, dataset: str, version: int) -> dict[str, Any]:
    with pool.connection() as conn, conn.transaction():
        if registry.get_version(conn, tenant.id, dataset, version) is None:
            raise not_found(f"Dataset {dataset!r} has no version {version} in your school group.")
        active = registry.lock_dataset(conn, tenant.id, dataset)
        if active != version:
            raise conflict("not_active", "Not the active version",
                           f"Only the active version can be rolled back; the active version is {active}.")
        stack = registry.activation_stack(conn, tenant.id, dataset)
        if len(stack) < 2:
            raise conflict("nothing_to_roll_back", "Nothing to roll back to",
                           f"No version was active before version {version}.")
        previous = stack[-2]
        build = builds.current_build(conn, tenant.id, dataset, previous, lock="share")
        prev_saved = registry.get_version(conn, tenant.id, dataset, previous)
        if build is None or prev_saved is None:
            raise conflict("not_built", "Not built", f"Version {previous} has no completed build to switch back to.")
        registry.set_active_version(conn, tenant.id, dataset, "rollback", version, previous)
        clean.point_view(conn, tenant.id, dataset, build.build_id, prev_saved.columns)
    return {"dataset": dataset, "active_version": previous}
