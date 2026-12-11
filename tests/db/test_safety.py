"""Keeping school groups apart, hostile names from school files, and errors."""
import pytest

from tests.db.helpers import Api, col

HOSTILE = [
    "marks; DROP TABLE raw_records",
    'x"); DROP TABLE raw_records; --',
    "Robert'); DELETE FROM raw_records; --",
    "\"quoted\" name",
    "naïve 列 🙂",
]


def _raw_count(db):
    return db.execute("SELECT count(*) FROM raw_records").fetchone()[0]


def test_hostile_column_names_do_no_harm(gv, db, make_dataset):
    rows = [{HOSTILE[0]: str(i), HOSTILE[1]: f"S{i}", HOSTILE[2]: "Y", HOSTILE[3]: "05/07/2026", HOSTILE[4]: "x"}
            for i in range(1, 21)]
    ds = make_dataset("green_valley", rows)
    before = _raw_count(db)
    cols = [col(HOSTILE[1], "student_id", pid=True), col(HOSTILE[0], "marks", "integer"),
            col(HOSTILE[2], "attendance_status", "boolean"), col(HOSTILE[3], "date", "date", format="DD/MM/YYYY"),
            col(HOSTILE[4], "remarks")]
    res = gv.suggest(ds, cols)
    assert res["decision"] == "needs_review"  # every date fits both orders
    done = gv.approve(res["suggestion_id"])
    job = gv.build(ds, done["version"])
    assert job["status"] == "succeeded" and job["rows_loaded"] == 20
    rows_out = gv.rows(ds, done["version"])
    assert rows_out[0]["marks"] == 1 and rows_out[0]["student_id"] == "S1"
    assert gv.get(f"/datasets/{ds}/rejected", params={"version": done["version"]}).status_code == 200
    assert _raw_count(db) == before


@pytest.mark.parametrize("name", ["students; DROP TABLE raw_records", "x'--", "../../etc", "%27%3B"])
def test_hostile_dataset_names_in_paths_are_just_not_found(gv, db, name):
    before = _raw_count(db)
    for path in (f"/datasets/{name}/versions", f"/datasets/{name}/rows", f"/datasets/{name}/versions/1"):
        r = gv.get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert r.headers["content-type"].startswith("application/problem+json")
    assert _raw_count(db) == before


def test_hostile_dataset_name_in_a_suggestion_is_refused(gv):
    r = gv.post("/suggestions", {"dataset": "x; DROP TABLE raw_records", "columns": [col("A", "other")]})
    assert r.status_code == 422


def test_another_groups_key_sees_nothing(app, sr, make_dataset):
    ds = make_dataset("sunrise", [{"Code": f"A{i}", "N": str(i)} for i in range(5)])
    res = sr.suggest(ds, [col("Code", "student_id", pid=True), col("N", "marks", "integer")])
    job_id = sr.post(f"/datasets/{ds}/builds", {"version": res["version"]}).json()["job_id"]
    sr.build(ds, res["version"])
    gv_key = Api(app, "sunrise", key="gv_live_7f3a9c51e2")  # Green Valley's key on Sunrise's paths
    for method, path, body in [
        ("get", f"/datasets/{ds}/versions", None), ("get", f"/datasets/{ds}/versions/1", None),
        ("get", f"/datasets/{ds}/rows", None), ("get", f"/datasets/{ds}/rejected?version=1", None),
        ("get", f"/suggestions/{res['suggestion_id']}", None), ("get", f"/jobs/{job_id}", None),
        ("post", f"/datasets/{ds}/builds", {"version": 1}),
        ("post", "/joins/check", {"left": {"dataset": ds, "column": "student_id"},
                                  "right": {"dataset": ds, "column": "student_id"}}),
        ("post", f"/suggestions/{res['suggestion_id']}/approve", {}),
        ("post", f"/datasets/{ds}/versions/1/activate", None),
    ]:
        r = getattr(gv_key, method)(path, **({"json": body} if method == "post" else {}))
        assert r.status_code == 404, (path, r.status_code, r.text)
        # Only the problem fields: no data, and nothing that says the dataset exists.
        assert set(r.json()) <= {"type", "title", "status", "detail", "instance", "request_id"}
        assert r.json()["detail"] == "Nothing exists at this address for your API key."
    # Green Valley on its own path, naming Sunrise's things by id or name, also gets 404.
    gv = Api(app, "green_valley")
    assert gv.get(f"/suggestions/{res['suggestion_id']}").status_code == 404
    assert gv.get(f"/jobs/{job_id}").status_code == 404
    assert gv.get(f"/datasets/{ds}/versions").status_code == 404


@pytest.mark.parametrize("key", [None, "", "wrong", "gv_live_7f3a9c51e"])
def test_missing_or_unknown_key_is_401_problem(app, key):
    headers = {} if key is None else {"X-Api-Key": key}
    r = app.get("/v1/tenants/green_valley/datasets/students/versions", headers=headers)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    assert set(r.json()) >= {"type", "title", "status", "detail"}


def test_errors_are_problem_json_with_a_request_id_and_no_stack_trace(gv, app):
    r = gv.post("/suggestions", {"dataset": "students", "columns": [col("A", "other", "number")]})
    assert r.status_code == 422 and r.json()["type"].endswith("invalid_request")
    assert "columns.0.type" in r.json()["detail"]
    r = gv.get("/no/such/endpoint")
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/problem+json")
    assert r.headers["x-request-id"]
    for resp in (r,):
        assert "Traceback" not in resp.text


def test_tenant_id_in_body_must_match_the_path(gv):
    r = gv.post("/suggestions", {"tenant_id": "sunrise", "dataset": "students", "columns": [col("A", "other")]})
    assert r.status_code == 422 and r.json()["type"].endswith("tenant_mismatch")


def test_request_id_is_echoed(gv):
    r = gv.client.get(gv.url("/datasets/nothing/versions"), headers={**gv.headers, "X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"


def test_an_unexpected_error_is_a_problem_500_logged_with_its_request_id(gv, monkeypatch):
    import json
    import logging

    from app.logs import JsonFormatter
    from app.services import suggestions

    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):  # format now, while the request's context is still set
            lines.append(JsonFormatter().format(record))

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret internal detail")

    handler = Capture()
    logging.getLogger("schoolsync.errors").addHandler(handler)
    monkeypatch.setattr(suggestions, "get", boom)
    try:
        r = gv.client.get("/v1/tenants/green_valley/suggestions/x", headers={**gv.headers, "X-Request-ID": "trace-500"})
    finally:
        logging.getLogger("schoolsync.errors").removeHandler(handler)
    assert r.status_code == 500 and r.headers["content-type"] == "application/problem+json"
    assert r.headers["x-request-id"] == "trace-500" and r.json()["request_id"] == "trace-500"
    assert "secret internal detail" not in r.text and "Traceback" not in r.text
    logged = [json.loads(line) for line in lines]
    assert logged and logged[0]["request_id"] == "trace-500" and logged[0]["tenant"] == "green_valley"
    assert "secret internal detail" in logged[0]["exception"]  # the trace is in the log, only
