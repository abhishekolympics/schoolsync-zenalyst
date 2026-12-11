"""PostgreSQL time limits: API connections cancel long statements and end idle transactions; builds,
which are long by design and can run on the API pool during an activation, lift both for themselves."""
import time

import psycopg
import pytest

from app.db import builds, clean
from app.db.pool import open_pool
from app.services import reading
from app.services.builder import run_build
from tests.db.helpers import col

STUDENTS = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]


def _show(conn, name):
    return conn.execute(f"SHOW {name}").fetchone()[0]


def test_api_connections_carry_the_default_limits_and_build_connections_none(app):
    with app.app.state.pool.connection() as conn:
        assert _show(conn, "statement_timeout") == "30s"
        assert _show(conn, "idle_in_transaction_session_timeout") == "1min"
    with app.app.state.worker._pool.connection() as conn:
        assert _show(conn, "statement_timeout") == "0"
        assert _show(conn, "idle_in_transaction_session_timeout") == "0"


def test_a_statement_over_the_limit_is_cancelled_and_the_connection_stays_usable(db_url):
    pool = open_pool(db_url, 1, statement_timeout_ms=200)
    try:
        with pool.connection() as conn:
            with pytest.raises(psycopg.errors.QueryCanceled):
                conn.execute("SELECT pg_sleep(2)")
            assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        pool.close()


def test_an_idle_transaction_is_ended_its_locks_released_and_the_pool_replaces_the_connection(db_url, db):
    pool = open_pool(db_url, 1, idle_in_transaction_timeout_ms=300)
    try:
        # The client sees either PostgreSQL's message (IdleInTransactionSessionTimeout, SQLSTATE 25P03, which
        # psycopg files under InternalError) or, if the socket closes first, an OperationalError.
        with pytest.raises((psycopg.errors.IdleInTransactionSessionTimeout, psycopg.OperationalError)), \
                pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(424242)")  # as if a request held a lock and hung
            time.sleep(1.0)
            assert db.execute("SELECT pg_try_advisory_xact_lock(424242)").fetchone()[0]  # already released
            conn.execute("SELECT 1")  # PostgreSQL closed this session
        with pool.connection() as conn:  # the broken connection was thrown away, not handed out again
            assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        pool.close()


def test_a_build_on_a_pool_with_tight_limits_still_succeeds_and_leaves_the_limits_in_place(
        gv, db, db_url, make_dataset, monkeypatch):
    ds = make_dataset("green_valley", [{"Code": f"S{i}", "Marks": str(i)} for i in range(50)])
    v = gv.suggest(ds, STUDENTS)["version"]
    finish = clean.finish_table

    def slow_finish(writer, build_id, columns):
        # A statement longer than the limit on the writer, while the reader sits idle in its transaction
        # for longer than the idle limit: what a large build does for real.
        writer.execute("SELECT pg_sleep(0.8)")
        finish(writer, build_id, columns)

    monkeypatch.setattr(clean, "finish_table", slow_finish)
    pool = open_pool(db_url, 4, statement_timeout_ms=300, idle_in_transaction_timeout_ms=300)
    try:
        job = builds.create_job(db, "green_valley", ds, v, None, status="running")  # as activation does
        assert run_build(pool, job)
        assert gv.get(f"/jobs/{job.job_id}").json()["status"] == "succeeded"
        assert len(gv.rows(ds, v)) == 50
        with pool.connection() as conn:  # SET LOCAL ended with the build's transactions
            assert _show(conn, "statement_timeout") == "300ms"
            assert _show(conn, "idle_in_transaction_session_timeout") == "300ms"
    finally:
        pool.close()


def test_a_cancelled_statement_is_a_503_problem_not_a_500(gv, monkeypatch):
    def slow_read(pool, *_args, **_kwargs):
        with pool.connection() as conn, conn.transaction():
            conn.execute("SET LOCAL statement_timeout = 100")
            conn.execute("SELECT pg_sleep(1)")

    monkeypatch.setattr(reading, "read_rows", slow_read)
    r = gv.get("/datasets/anything/rows")
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.headers["retry-after"] == "5"
    body = r.json()
    assert body["type"].endswith(":timeout") and body["request_id"]
    assert "pg_sleep" not in r.text  # no SQL or internals in the answer
