"""Build jobs. The queue is the builds table itself: a worker claims the oldest queued row with
FOR UPDATE SKIP LOCKED, so several workers (or service processes) never take the same job."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import psycopg


@dataclass(frozen=True, slots=True)
class BuildJob:
    id: int
    job_id: uuid.UUID
    tenant_id: str
    dataset: str
    version: int
    request_id: str | None


@dataclass(frozen=True, slots=True)
class CurrentBuild:
    build_id: int
    raw_count: int
    raw_max_id: int


def create_job(conn: psycopg.Connection, tenant: str, dataset: str, version: int,
               request_id: str | None, status: str = "queued") -> BuildJob:
    job_id = uuid.uuid4()
    build_id = conn.execute(
        "INSERT INTO builds (job_id, tenant_id, dataset, version, status, request_id, started_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s = 'running' THEN now() END) RETURNING id",
        (job_id, tenant, dataset, version, status, request_id, status)).fetchone()[0]
    return BuildJob(build_id, job_id, tenant, dataset, version, request_id)


def queued_job(conn: psycopg.Connection, tenant: str, dataset: str, version: int) -> uuid.UUID | None:
    row = conn.execute("SELECT job_id FROM builds WHERE tenant_id = %s AND dataset = %s AND version = %s "
                       "AND status = 'queued' ORDER BY id LIMIT 1", (tenant, dataset, version)).fetchone()
    return row[0] if row else None


def get_job(conn: psycopg.Connection, tenant: str, job_id: uuid.UUID) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT job_id, dataset, version, status, rows_received, rows_loaded, rows_rejected, error "
        "FROM builds WHERE job_id = %s AND tenant_id = %s", (job_id, tenant)).fetchone()
    if row is None:
        return None
    keys = ("job_id", "dataset", "version", "status", "rows_received", "rows_loaded", "rows_rejected", "error")
    out = dict(zip(keys, row, strict=True))
    out["job_id"] = str(out["job_id"])
    return out


def claim_next(conn: psycopg.Connection) -> BuildJob | None:
    row = conn.execute("""
        UPDATE builds SET status = 'running', started_at = now(), heartbeat_at = now()
        WHERE id = (SELECT id FROM builds WHERE status = 'queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
        RETURNING id, job_id, tenant_id, dataset, version, request_id
    """).fetchone()
    return BuildJob(*row) if row else None


# Advisory-lock namespace for build jobs: (JOB_LOCK, build id). A running build holds its job's lock for its
# whole run, so a job is never run twice at once, even if it is wrongly thought dead and queued again.
JOB_LOCK = 51_517


def try_lock_job(conn: psycopg.Connection, build_id: int) -> bool:
    return conn.execute("SELECT pg_try_advisory_lock(%s, %s)", (JOB_LOCK, build_id)).fetchone()[0]


def unlock_job(conn: psycopg.Connection, build_id: int) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s, %s)", (JOB_LOCK, build_id))


def beat(conn: psycopg.Connection, build_id: int) -> None:
    conn.execute("UPDATE builds SET heartbeat_at = now() WHERE id = %s AND status = 'running'", (build_id,))


def report_progress(conn: psycopg.Connection, build_id: int, received: int, loaded: int, rejected: int) -> None:
    conn.execute("UPDATE builds SET rows_received = %s, rows_loaded = %s, rows_rejected = %s, heartbeat_at = now() "
                 "WHERE id = %s AND status = 'running'", (received, loaded, rejected, build_id))


def mark_succeeded(conn: psycopg.Connection, build_id: int, received: int, loaded: int, rejected: int,
                   raw_count: int, raw_max_id: int) -> None:
    conn.execute(
        "UPDATE builds SET status = 'succeeded', rows_received = %s, rows_loaded = %s, rows_rejected = %s, "
        "raw_count = %s, raw_max_id = %s, error = NULL, finished_at = now() WHERE id = %s",
        (received, loaded, rejected, raw_count, raw_max_id, build_id))


def mark_failed(conn: psycopg.Connection, build_id: int, error: str) -> None:
    conn.execute("UPDATE builds SET status = 'failed', error = %s, finished_at = now() WHERE id = %s",
                 (error, build_id))


def requeue_stale(conn: psycopg.Connection, stale_seconds: int) -> int:
    """Jobs left 'running' by a process that died go back to the queue. A build is one transaction, so a
    dead build left nothing behind; running it again is safe. A job whose lock is still held is alive,
    however old its heartbeat, and is left alone."""
    return conn.execute(
        "UPDATE builds b SET status = 'queued', heartbeat_at = NULL WHERE status = 'running' "
        "AND coalesce(heartbeat_at, started_at, created_at) < now() - make_interval(secs => %s) "
        "AND NOT EXISTS (SELECT 1 FROM pg_locks l WHERE l.locktype = 'advisory' AND l.objsubid = 2 "
        "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND l.classid = %s AND l.objid::text::bigint = b.id)",
        (stale_seconds, JOB_LOCK)).rowcount


def current_build(conn: psycopg.Connection, tenant: str, dataset: str, version: int,
                  lock: str | None = None) -> CurrentBuild | None:
    """The completed build readers of a version see.

    lock='share' is what readers use: it holds the pointer for the rest of their transaction, so a
    finishing build waits for them before it drops the table they are reading.
    """
    # The locking read touches current_builds alone. With a join, a reader that waited for a swap would have
    # Postgres re-check the joined row against the *old* build and drop the row (a false "not built").
    suffix = {None: "", "share": " FOR SHARE", "update": " FOR UPDATE"}[lock]
    row = conn.execute("SELECT build_id FROM current_builds WHERE tenant_id = %s AND dataset = %s AND version = %s"
                       + suffix, (tenant, dataset, version)).fetchone()
    if row is None:
        return None
    raw_count, raw_max_id = conn.execute(
        "SELECT coalesce(raw_count, 0), coalesce(raw_max_id, 0) FROM builds WHERE id = %s", (row[0],)).fetchone()
    return CurrentBuild(row[0], raw_count, raw_max_id)


def latest_built_version(conn: psycopg.Connection, tenant: str, dataset: str) -> int | None:
    row = conn.execute("SELECT max(version) FROM current_builds WHERE tenant_id = %s AND dataset = %s",
                       (tenant, dataset)).fetchone()
    return row[0] if row else None
