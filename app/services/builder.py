"""Building clean tables, and the background worker that runs build jobs.

A build is one database transaction: create clean.b_<id>, COPY the converted rows in, record rejected
values, move repeated IDs out, index, then swap the version's pointer to the new table and drop the old
one. Readers keep seeing the previous build until that commit; a crash leaves nothing half-built behind.

Rows are converted in Python with the same casting code the checks use (app/rules/casting.py) and
written with COPY, so the work is streamed in batches, never one INSERT per row.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import psycopg
from psycopg_pool import ConnectionPool

from app.db import builds, clean, raw, registry
from app.db.builds import BuildJob
from app.logs import request_id_var, tenant_var
from app.problems import not_found
from app.rules.convert import RowConverter
from app.rules.model import Column
from app.tenancy import Tenant

log = logging.getLogger("schoolsync.builds")
PROGRESS_EVERY = 25_000
HEARTBEAT_SECONDS = 5.0
_REJECTED_COPY = ("COPY rejected_values (build_id, seq, source_file, source_row, column_name, value, reason) "
                  "FROM STDIN")


@dataclass(frozen=True, slots=True)
class BuildCounts:
    received: int
    loaded: int
    rejected: int


def enqueue(pool: ConnectionPool, worker: BuildWorker | None, tenant: Tenant, dataset: str, version: int,
            request_id: str | None) -> str:
    """Queue a build and return its job ID. If a build of this version is still waiting in the queue, that
    job is returned instead: it hasn't read any rows yet, so it will build from the latest ones anyway."""
    with pool.connection() as conn, conn.transaction():
        if registry.get_version(conn, tenant.id, dataset, version) is None:
            raise not_found(f"Dataset {dataset!r} has no version {version} in your school group.")
        registry.lock_dataset(conn, tenant.id, dataset)  # two requests at once can't both queue a job
        job_id = builds.queued_job(conn, tenant.id, dataset, version)
        if job_id is None:
            job_id = builds.create_job(conn, tenant.id, dataset, version, request_id).job_id
    if worker is not None:
        worker.notify()
    return str(job_id)


def run_build(pool: ConnectionPool, job: BuildJob) -> bool:
    """Run one build job to the end. Returns True on success; failures are recorded on the job, not raised.

    A side connection holds the job's advisory lock (so the job can't run twice at once) and carries the
    heartbeat, beaten by a thread every few seconds whatever phase the build is in, and the progress counts.
    """
    tenant_token, request_token = tenant_var.set(job.tenant_id), request_id_var.set(job.request_id)
    started = time.perf_counter()
    context = {"job_id": str(job.job_id), "dataset": job.dataset, "version": job.version}
    try:
        with pool.connection() as side:
            if not builds.try_lock_job(side, job.id):
                log.warning("build already running in another worker; skipped", extra=context)
                return False
            heartbeat = _Heartbeat(side, job.id)
            heartbeat.start()
            try:
                counts = _build(pool, side, job)
            except Exception:
                log.exception("build failed", extra=context)
                builds.mark_failed(side, job.id, f"The build failed unexpectedly; the service log has the details "
                                                 f"for job {job.job_id}. Nothing was changed: readers still see "
                                                 f"the previous build.")
                return False
            finally:
                heartbeat.stop()
                builds.unlock_job(side, job.id)  # session lock: release before the connection goes back
        log.info("build succeeded", extra={**context, "rows_received": counts.received,
                                           "rows_loaded": counts.loaded, "rows_rejected": counts.rejected,
                                           "seconds": round(time.perf_counter() - started, 2)})
        return True
    finally:
        tenant_var.reset(tenant_token)
        request_id_var.reset(request_token)


class _Heartbeat:
    """Marks the job alive every HEARTBEAT_SECONDS until stopped (psycopg connections are thread-safe)."""

    def __init__(self, conn: psycopg.Connection, build_id: int) -> None:
        self._conn, self._build_id = conn, build_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{build_id}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                builds.beat(self._conn, self._build_id)
            except Exception:
                log.warning("could not record a build heartbeat", exc_info=True)


def _build(pool: ConnectionPool, side: psycopg.Connection, job: BuildJob) -> BuildCounts:
    with pool.connection() as conn:
        version = registry.get_version(conn, job.tenant_id, job.dataset, job.version)
    if version is None:
        raise LookupError(f"version {job.version} of {job.dataset} disappeared")
    columns = version.columns
    converter = RowConverter(columns)
    rejected: list[tuple] = []
    received = loaded = rejected_rows = 0

    with pool.connection() as reader, pool.connection() as writer, reader.transaction():
        # One snapshot for the whole read, so the counts and the rows always agree.
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _lift_time_limits(reader)  # idle while the writer finishes the table
        raw_count, raw_max_id = raw.watermark(reader, job.tenant_id, job.dataset)
        with writer.transaction():
            _lift_time_limits(writer)  # the COPY is one statement as long as the whole stream
            clean.create_table(writer, job.id, columns)
            with writer.cursor() as cur, cur.copy(clean.copy_statement(job.id, columns)) as copy:
                for raw_id, row in raw.stream_rows(reader, job.tenant_id, job.dataset):
                    received += 1
                    values, problems = converter.convert(row.data)
                    if problems:
                        rejected_rows += 1
                        rejected.extend((job.id, received, row.source_file, row.source_row, p.column, p.value,
                                         p.reason) for p in problems)
                    else:
                        loaded += 1
                        copy.write_row((received, raw_id, row.source_file, row.source_row, *values))
                    if received % PROGRESS_EVERY == 0:
                        builds.report_progress(side, job.id, received, loaded, rejected_rows)
            if rejected:
                with writer.cursor() as cur, cur.copy(_REJECTED_COPY) as copy:
                    for item in rejected:
                        copy.write_row(item)
            repeats = clean.reject_duplicate_ids(writer, job.id, columns)
            loaded -= repeats
            rejected_rows += repeats
            clean.finish_table(writer, job.id, columns)
            _swap_in(writer, job, columns)
            builds.mark_succeeded(writer, job.id, received, loaded, rejected_rows, raw_count, raw_max_id)
    return BuildCounts(received, loaded, rejected_rows)


def _lift_time_limits(conn: psycopg.Connection) -> None:
    """Turn off the pool's statement and idle-in-transaction limits until this transaction ends.

    A build takes as long as the dataset is big, and it can run on the API pool, which has limits (an
    activation builds first, inside the request). set_config(..., true) is SET LOCAL: when the transaction
    ends, the connection goes back to the pool with its limits as they were.
    """
    conn.execute("SELECT set_config('statement_timeout', '0', true), "
                 "set_config('idle_in_transaction_session_timeout', '0', true)")


def _swap_in(conn: psycopg.Connection, job: BuildJob, columns: list[Column]) -> None:
    """Point the version at the new build and drop the build it replaces, inside the build's transaction.

    The FOR UPDATE on the pointer waits for readers holding it FOR SHARE, so nobody is reading the old
    table when it is dropped; readers that arrive meanwhile wait for the commit, then read the new one.
    """
    active = registry.lock_dataset(conn, job.tenant_id, job.dataset)
    old = builds.current_build(conn, job.tenant_id, job.dataset, job.version, lock="update")
    if old is None:
        conn.execute("INSERT INTO current_builds (tenant_id, dataset, version, build_id) VALUES (%s, %s, %s, %s)",
                     (job.tenant_id, job.dataset, job.version, job.id))
    else:
        conn.execute("UPDATE current_builds SET build_id = %s WHERE tenant_id = %s AND dataset = %s AND version = %s",
                     (job.id, job.tenant_id, job.dataset, job.version))
    if active == job.version:
        clean.point_view(conn, job.tenant_id, job.dataset, job.id, columns)
    if old is not None:
        conn.execute("DELETE FROM rejected_values WHERE build_id = %s", (old.build_id,))
        clean.drop_table(conn, old.build_id)


class BuildWorker:
    """Background threads inside the service that take queued build jobs from the builds table.

    Several workers, or several service processes, can run side by side: claiming uses SKIP LOCKED.
    In production this would be a separate worker deployment reading the same table (see the ADR).
    """

    def __init__(self, pool: ConnectionPool, threads: int, poll_seconds: float, stale_seconds: int) -> None:
        self._pool = pool
        self._threads_wanted = threads
        self._poll = poll_seconds
        self._stale = stale_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_sweep = 0.0

    def start(self) -> None:
        self._sweep()
        for i in range(self._threads_wanted):
            t = threading.Thread(target=self._loop, name=f"build-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def notify(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 30) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)

    def _sweep(self) -> None:
        with self._pool.connection() as conn:
            n = builds.requeue_stale(conn, self._stale)
        if n:
            log.warning("requeued stale build jobs", extra={"jobs": n})
        self._last_sweep = time.monotonic()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if time.monotonic() - self._last_sweep > self._stale / 2:
                    self._sweep()
                with self._pool.connection() as conn:
                    job = builds.claim_next(conn)
            except Exception:
                log.exception("could not claim a build job")
                job = None
                self._stop.wait(self._poll)
            if job is not None:
                run_build(self._pool, job)
                continue
            self._wake.wait(self._poll)
            self._wake.clear()
