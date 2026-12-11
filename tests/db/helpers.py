"""Helpers for the database tests: a small client per school group, and a column builder."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
KEYS = {"green_valley": "gv_live_7f3a9c51e2", "sunrise": "sr_live_2b81d4a6f0"}


class Api:
    def __init__(self, client: TestClient, tenant: str, key: str | None = None):
        self.client, self.tenant = client, tenant
        self.headers = {"X-Api-Key": KEYS[tenant] if key is None else key}

    def url(self, path: str, tenant: str | None = None) -> str:
        return f"/v1/tenants/{tenant or self.tenant}{path}"

    def get(self, path, **kw):
        return self.client.get(self.url(path), headers=self.headers, **kw)

    def post(self, path, json=None, **kw):
        return self.client.post(self.url(path), json=json, headers=self.headers, **kw)

    def suggest(self, dataset, columns, expect=201):
        r = self.post("/suggestions", {"dataset": dataset, "columns": columns})
        assert r.status_code == expect, r.text
        return r.json()

    def approve(self, sid, columns=None, expect=200):
        r = self.post(f"/suggestions/{sid}/approve", {"approved_by": "tests", "columns": columns or []})
        assert r.status_code == expect, r.text
        return r.json()

    def build(self, dataset, version, timeout=60):
        r = self.post(f"/datasets/{dataset}/builds", {"version": version})
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get(f"/jobs/{job_id}").json()
            if job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(0.05)
        raise AssertionError("build did not finish")

    def rows(self, dataset, version=None, limit=1000, kind="rows"):
        out, cursor = [], None
        while True:
            params = {"limit": limit}
            if version is not None:
                params["version"] = version
            if cursor:
                params["cursor"] = cursor
            r = self.get(f"/datasets/{dataset}/{kind}", params=params)
            assert r.status_code == 200, r.text
            body = r.json()
            out.extend(body["rows" if kind == "rows" else "items"])
            cursor = body["next_cursor"]
            if not cursor:
                return out


def col(source, meaning, typ="text", empty=False, pid=False, **extra):
    return {"source_name": source, "meaning": meaning, "type": typ, "can_be_empty": empty, "part_of_id": pid, **extra}


def loader_ddl() -> str:
    """raw_records exactly as seed/load_seed.py creates it."""
    spec = importlib.util.spec_from_file_location("load_seed", ROOT / "seed" / "load_seed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.DDL
