"""The build queue: failed builds, repeated requests, and jobs that look dead but aren't."""
import time

from app.db import builds, clean
from tests.db.helpers import col

STUDENTS = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]


def _wait(gv, job_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = gv.get(f"/jobs/{job_id}").json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish")


def _dataset(make_dataset):
    return make_dataset("green_valley", [{"Code": f"S{i}", "Marks": str(i)} for i in range(20)])


def test_a_failed_build_is_reported_and_readers_keep_the_previous_build(gv, make_dataset, monkeypatch):
    ds = _dataset(make_dataset)
    v = gv.suggest(ds, STUDENTS)["version"]
    assert gv.build(ds, v)["status"] == "succeeded"

    def broken(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(clean, "finish_table", broken)
    job = gv.build(ds, v)
    assert job["status"] == "failed"
    assert "disk full" not in job["error"] and "previous build" in job["error"]  # actionable, no internals
    assert len(gv.rows(ds, v)) == 20  # the earlier build is untouched


def test_a_second_build_request_while_one_is_queued_returns_the_same_job(gv, make_dataset, monkeypatch):
    ds = _dataset(make_dataset)
    v = gv.suggest(ds, STUDENTS)["version"]
    monkeypatch.setattr(builds, "claim_next", lambda conn: None)  # hold the workers so the job stays queued
    first = gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"]
    second = gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"]
    assert first == second
    assert gv.get(f"/jobs/{first}").json()["status"] == "queued"
    monkeypatch.undo()
    gv.client.app.state.worker.notify()
    assert _wait(gv, first)["status"] == "succeeded"


def test_a_job_whose_lock_is_held_is_never_requeued_however_old_its_heartbeat(gv, db, make_dataset):
    ds = _dataset(make_dataset)
    v = gv.suggest(ds, STUDENTS)["version"]
    job = builds.create_job(db, "green_valley", ds, v, None, status="running")
    db.execute("UPDATE builds SET heartbeat_at = now() - interval '1 hour' WHERE id = %s", (job.id,))
    assert builds.try_lock_job(db, job.id)  # as if a worker in another process were still building it
    try:
        builds.requeue_stale(db, 30)
        assert gv.get(f"/jobs/{job.job_id}").json()["status"] == "running"
    finally:
        builds.unlock_job(db, job.id)
    # Now nobody holds it: it really is dead, so it goes back to the queue and a worker finishes it.
    assert builds.requeue_stale(db, 30) == 1
    gv.client.app.state.worker.notify()
    assert _wait(gv, job.job_id)["status"] == "succeeded"
