"""(Bonus) Switching versions without downtime."""
import threading

import psycopg

from tests.db.helpers import col

BASE = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]


def _dataset(make_dataset, n=300):
    return make_dataset("green_valley", [{"Code": f"S{i}", "Marks": str(i % 100), "House": "Red"} for i in range(n)])


def test_activate_widen_and_roll_back(gv, db, make_dataset):
    ds = _dataset(make_dataset)
    v1 = gv.suggest(ds, BASE)["version"]
    r = gv.post(f"/datasets/{ds}/versions/{v1}/activate")  # builds v1 first, since it was never built
    assert r.status_code == 200 and r.json() == {"dataset": ds, "active_version": v1}
    assert gv.post(f"/datasets/{ds}/versions/{v1}/activate").json()["active_version"] == v1  # no-op
    v2 = gv.suggest(ds, [BASE[0], col("Marks", "marks", "decimal", empty=True)])
    assert v2["change_type"] == "type_widened"
    # Built but not active: readers without ?version= still see v1.
    assert gv.get(f"/datasets/{ds}/rows", params={"limit": 1}).json()["version"] == v1
    assert gv.post(f"/datasets/{ds}/versions/{v2['version']}/activate").json()["active_version"] == v2["version"]
    assert gv.get(f"/datasets/{ds}/rows", params={"limit": 1}).json()["version"] == v2["version"]
    # The dashboard view follows the active version.
    view_type = db.execute(
        "SELECT data_type FROM information_schema.columns WHERE table_schema = 't_green_valley' "
        "AND table_name = %s AND column_name = 'marks'", (ds,)).fetchone()[0]
    assert view_type == "numeric"
    assert gv.post(f"/datasets/{ds}/versions/{v1}/rollback").status_code == 409  # v1 isn't active
    r = gv.post(f"/datasets/{ds}/versions/{v2['version']}/rollback")
    assert r.status_code == 200 and r.json()["active_version"] == v1
    assert gv.get(f"/datasets/{ds}/rows", params={"limit": 1}).json()["version"] == v1
    r = gv.post(f"/datasets/{ds}/versions/{v1}/rollback")  # nothing was active before v1
    assert r.status_code == 409 and r.json()["type"].endswith("nothing_to_roll_back")


def test_activation_is_refused_when_rows_would_be_lost(gv, db, make_dataset):
    ds = _dataset(make_dataset, n=1000)  # one bad value in 1,001 is under the 0.1% limit
    wide = gv.suggest(ds, [BASE[0], col("Marks", "marks", "decimal", empty=True)])["version"]
    with db.cursor() as cur:  # half marks arrive: fine as decimals, not as whole numbers
        cur.execute("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) VALUES "
                    "('green_valley', %s, 'term2.csv', 1, %s)", (ds, psycopg.types.json.Jsonb(
                        {"Code": "S9999", "Marks": "78.5"})))
    assert gv.post(f"/datasets/{ds}/versions/{wide}/activate").status_code == 200
    narrow = gv.suggest(ds, BASE)  # decimal -> integer is not a widening: a person must approve it
    assert narrow["decision"] == "needs_review"
    narrow = gv.approve(narrow["suggestion_id"])
    r = gv.post(f"/datasets/{ds}/versions/{narrow['version']}/activate")
    assert r.status_code == 409 and r.json()["type"].endswith("activation_refused")
    assert r.json()["rows_lost"] == 1
    assert gv.get(f"/datasets/{ds}/rows", params={"limit": 1}).json()["version"] == wide  # nothing changed


def test_activation_is_refused_when_totals_would_change(gv, make_dataset):
    ds = make_dataset("green_valley", [{"Code": f"S{i}", "Marks": str(i), "Bonus": "1"} for i in range(50)])
    v1 = gv.suggest(ds, BASE)["version"]
    assert gv.post(f"/datasets/{ds}/versions/{v1}/activate").status_code == 200
    # Same meaning, different source column: every row still loads, but the marks total changes.
    swapped = gv.suggest(ds, [BASE[0], col("Bonus", "marks", "integer", empty=True)])
    assert (swapped["decision"], swapped["change_type"]) == ("approved", "column_renamed")
    v2 = swapped["version"]
    r = gv.post(f"/datasets/{ds}/versions/{v2}/activate")
    assert r.status_code == 409 and r.json()["totals_changed"] == ["marks"]


def test_readers_never_fail_or_see_a_mix_during_activation_and_rollback(gv, make_dataset):
    ds = _dataset(make_dataset, n=3000)
    v1 = gv.suggest(ds, BASE)["version"]
    v2 = gv.suggest(ds, [*BASE, col("House", "house", empty=True)])["version"]  # adds a visible column
    assert gv.post(f"/datasets/{ds}/versions/{v1}/activate").status_code == 200
    gv.build(ds, v1)
    stop, problems, answers = threading.Event(), [], []

    def reader():
        while not stop.is_set():
            r = gv.get(f"/datasets/{ds}/rows", params={"limit": 1000})
            if r.status_code != 200:
                problems.append((r.status_code, r.json().get("type"), r.json().get("detail")))
                continue
            body = r.json()
            keys = {frozenset(row) for row in body["rows"]}
            expected = {"house" in k for k in keys}
            # Every row has the same columns, and they are the columns of the version reported.
            if len(keys) != 1 or expected != {body["version"] == v2}:
                problems.append(("mixed", body["version"]))
            answers.append(body["version"])

    threads = [threading.Thread(target=reader) for _ in range(4)]
    [t.start() for t in threads]
    try:
        for _ in range(3):
            assert gv.post(f"/datasets/{ds}/versions/{v2}/activate").status_code == 200
            gv.build(ds, v2)  # a rebuild of the active version swaps its table under the readers too
            assert gv.post(f"/datasets/{ds}/versions/{v2}/rollback").status_code == 200
    finally:
        stop.set()
        [t.join() for t in threads]
    assert problems == []
    assert {v1, v2} <= set(answers)
