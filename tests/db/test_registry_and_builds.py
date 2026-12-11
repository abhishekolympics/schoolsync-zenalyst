"""Versions, approvals, builds, reading and joins against a real database."""
import threading

import psycopg
import pytest

from tests.db.helpers import col, loader_ddl


def test_migration_created_every_table(db):
    names = {r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    assert {"datasets", "schema_versions", "suggestions", "builds", "current_builds", "rejected_values",
            "activations", "alembic_version"} <= names
    assert db.execute("SELECT to_regnamespace('clean') IS NOT NULL").fetchone()[0]


def test_migration_creates_raw_records_exactly_like_the_seed_loader(db):
    columns = db.execute("SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                         "WHERE table_schema = 'public' AND table_name = 'raw_records' ORDER BY ordinal_position")
    assert [c[0] for c in columns] == ["id", "tenant_id", "dataset", "source_file", "source_row", "row_data",
                                       "received_at"]
    assert db.execute("SELECT to_regclass('raw_records_tenant_dataset_idx') IS NOT NULL").fetchone()[0]
    db.execute(loader_ddl())  # `make seed` after `make migrate` still works: the loader's DDL is a no-op


def test_needs_review_then_approve_with_changes(gv, make_dataset):
    ds = make_dataset("green_valley", [{"R": "000123", "M": "AB"}, {"R": "000124", "M": "40"}])
    res = gv.suggest(ds, [col("R", "student_id", "integer", pid=True), col("M", "marks", "integer")])
    assert res["decision"] == "needs_review" and res["version"] is None
    assert gv.get(f"/suggestions/{res['suggestion_id']}").json()["decision"] == "needs_review"
    # Still failing data checks: 409, with the new result, and nothing saved.
    r = gv.post(f"/suggestions/{res['suggestion_id']}/approve", {"columns": [{"source_name": "R", "type": "text"}]})
    assert r.status_code == 409 and r.json()["type"].endswith("checks_failed")
    assert r.json()["result"]["decision"] == "needs_review"
    assert gv.get(f"/datasets/{ds}/versions").json()["versions"] == []
    # Unknown column in the changes: 422.
    r = gv.post(f"/suggestions/{res['suggestion_id']}/approve", {"columns": [{"source_name": "Nope", "type": "text"}]})
    assert r.status_code == 422
    done = gv.approve(res["suggestion_id"], [{"source_name": "R", "type": "text"},
                                             {"source_name": "M", "empty_values": ["AB"], "can_be_empty": True}])
    assert (done["decision"], done["version"], done["change_type"]) == ("approved", 1, "first_version")
    assert gv.get(f"/suggestions/{res['suggestion_id']}").json()["version"] == 1
    gv.approve(res["suggestion_id"], expect=409)  # already approved
    saved = gv.get(f"/datasets/{ds}/versions/1").json()
    marks = next(c for c in saved["columns"] if c["source_name"] == "M")
    assert marks["empty_values"] == ["AB"] and marks["can_be_empty"] is True


def test_same_design_submitted_concurrently_makes_one_version(gv, make_dataset):
    ds = make_dataset("green_valley", [{"Code": f"S{i}"} for i in range(50)])
    results = []

    def submit():
        results.append(gv.suggest(ds, [col("Code", "student_id", pid=True)]))

    threads = [threading.Thread(target=submit) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert {r["version"] for r in results} == {1}
    assert len(gv.get(f"/datasets/{ds}/versions").json()["versions"]) == 1


def test_saved_versions_cannot_be_changed_even_in_sql(db, gv, make_dataset):
    ds = make_dataset("green_valley", [{"Code": "S1"}])
    gv.suggest(ds, [col("Code", "student_id", pid=True)])
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        db.execute("UPDATE schema_versions SET change_type = 'other' WHERE dataset = %s", (ds,))
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("DELETE FROM schema_versions WHERE dataset = %s", (ds,))


def test_the_lowest_file_and_row_keeps_a_repeated_id(gv, db, make_dataset):
    ds = make_dataset("green_valley", [("b.csv", 1, {"Code": "S1", "Marks": "10"})])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)])
    assert v["decision"] == "approved"
    with db.cursor() as cur:  # a new file arrives, sorting before the first one
        cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                        "VALUES ('green_valley', %s, %s, %s, %s)", [
                            (ds, "a.csv", 1, psycopg.types.json.Jsonb({"Code": "S1", "Marks": "20"})),
                            (ds, "a.csv", 2, psycopg.types.json.Jsonb({"Code": "S2", "Marks": "x", "Extra": "?"})),
                        ])
    job = gv.build(ds, v["version"])
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (3, 1, 2)
    assert gv.rows(ds, v["version"]) == [{"source_file": "a.csv", "source_row": 1, "student_id": "S1", "marks": 20}]
    items = gv.rows(ds, v["version"], kind="rejected")
    assert [(i["source_file"], i["source_row"], i["reason"]) for i in items] == [
        ("a.csv", 2, "cannot_convert"), ("b.csv", 1, "duplicate_id")]


def test_build_reasons_with_a_saved_version(gv, db, make_dataset):
    good = [{"Code": f"S{i}", "Marks": str(i)} for i in range(1, 2001)]
    ds = make_dataset("green_valley", good)
    v = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)])
    assert v["decision"] == "approved"
    # New rows arrive after the version was saved: one bad value, one repeated ID, one empty ID.
    with db.cursor() as cur:
        cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                        "VALUES ('green_valley', %s, %s, %s, %s)", [
                            (ds, "z.csv", 1, psycopg.types.json.Jsonb({"Code": "S5", "Marks": "1"})),
                            (ds, "z.csv", 2, psycopg.types.json.Jsonb({"Code": "S9999", "Marks": "x"})),
                            (ds, "z.csv", 3, psycopg.types.json.Jsonb({"Code": "", "Marks": "1"})),
                        ])
    job = gv.build(ds, v["version"])
    assert (job["status"], job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (
        "succeeded", 2003, 2000, 3)
    items = gv.rows(ds, v["version"], kind="rejected", limit=2)
    assert [(i["source_file"], i["source_row"], i["column"], i["value"], i["reason"]) for i in items] == [
        ("z.csv", 1, None, None, "duplicate_id"),
        ("z.csv", 2, "Marks", "x", "cannot_convert"),
        ("z.csv", 3, "Code", "", "empty_not_allowed"),
    ]
    rows = gv.rows(ds, v["version"], limit=333)
    assert len(rows) == 2000 and rows[0] == {"source_file": "test.csv", "source_row": 1, "student_id": "S1",
                                             "marks": 1}
    # Rebuilding replaces the table and the rejected values: nothing doubles, the old table is gone.
    tables_before = db.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'clean'").fetchone()[0]
    again = gv.build(ds, v["version"])
    assert (again["rows_loaded"], again["rows_rejected"]) == (2000, 3)
    assert len(gv.rows(ds, v["version"])) == 2000 and len(gv.rows(ds, v["version"], kind="rejected")) == 3
    assert db.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'clean'").fetchone()[0] == tables_before


def test_versions_live_side_by_side(gv, make_dataset):
    ds = make_dataset("green_valley", [{"Code": f"S{i}", "Marks": str(i), "House": "Red"} for i in range(10)])
    v1 = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer")])["version"]
    v2 = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer"),
                         col("House", "house", empty=True)])["version"]
    assert gv.get(f"/datasets/{ds}/rows").status_code == 409  # nothing built yet
    gv.build(ds, v1)
    gv.build(ds, v2)
    assert "house" not in gv.rows(ds, v1)[0] and gv.rows(ds, v2)[0]["house"] == "Red"
    page = gv.get(f"/datasets/{ds}/rows", params={"limit": 4}).json()
    assert page["version"] == v2  # no version given: the highest built version
    nxt = gv.get(f"/datasets/{ds}/rows", params={"limit": 4, "cursor": page["next_cursor"]}).json()
    assert nxt["version"] == v2 and [r["source_row"] for r in nxt["rows"]] == [5, 6, 7, 8]
    bad = gv.get(f"/datasets/{ds}/rows", params={"version": v1, "cursor": page["next_cursor"]})
    assert bad.status_code == 422 and bad.json()["type"].endswith("invalid_cursor")
    assert gv.get(f"/datasets/{ds}/rows", params={"limit": 1001}).status_code == 422
    assert gv.get(f"/datasets/{ds}/versions/99").status_code == 404
    assert gv.get(f"/datasets/{ds}/versions/abc").status_code == 404


def test_join_checks(gv, make_dataset):
    # S1 is in two sections: the student list is unique on (student, section), not on student alone.
    students = make_dataset("green_valley", [{"R": f"S{i}", "Sec": "A"} for i in range(10)] + [{"R": "S1", "Sec": "B"}])
    marks = make_dataset("green_valley", [{"R": f"S{i % 10}", "Sub": str(i)} for i in range(40)])
    s = gv.suggest(students, [col("R", "student_id", pid=True), col("Sec", "section", pid=True)])["version"]
    m = gv.suggest(marks, [col("R", "student_id"), col("Sub", "subject", "integer", pid=True)])["version"]
    r = gv.post("/joins/check", {"left": {"dataset": marks, "column": "student_id"},
                                 "right": {"dataset": students, "column": "student_id"}})
    assert r.status_code == 409 and r.json()["type"].endswith("not_built")
    gv.build(students, s)
    gv.build(marks, m)
    body = gv.post("/joins/check", {"left": {"dataset": marks, "column": "student_id"},
                                    "right": {"dataset": students, "column": "student_id"}}).json()
    assert body == {"left_rows": 40, "right_rows": 11, "left_unique": False, "right_unique": False,
                    "match_rate": 1.0, "kind": "many_to_many", "double_counts": True, "decision": "unsafe"}
    one_side = gv.post("/joins/check", {"left": {"dataset": marks, "column": "student_id"},
                                        "right": {"dataset": students, "column": "student_id", "version": s}}).json()
    assert one_side["right_unique"] is False
    r = gv.post("/joins/check", {"left": {"dataset": marks, "column": "subject"},
                                 "right": {"dataset": students, "column": "student_id"}})
    assert r.status_code == 422 and r.json()["type"].endswith("type_mismatch")
    r = gv.post("/joins/check", {"left": {"dataset": marks, "column": "exam"},
                                 "right": {"dataset": students, "column": "student_id"}})
    assert r.status_code == 422 and r.json()["type"].endswith("column_not_in_version")


def test_missing_column_suggestion_is_rejected_but_recorded(gv, make_dataset):
    ds = make_dataset("green_valley", [{"A": "1"}])
    res = gv.suggest(ds, [col("A", "student_id", pid=True), col("Ghost", "remarks", empty=True)])
    assert res["decision"] == "rejected" and res["version"] is None
    assert gv.get(f"/suggestions/{res['suggestion_id']}").status_code == 200
