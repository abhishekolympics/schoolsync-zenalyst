"""Database tests: the whole service in-process (FastAPI TestClient) against a real PostgreSQL at
TEST_DATABASE_URL. The test database is wiped and migrated from empty at the start of the session."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from tests.db.helpers import Api

ROOT = Path(__file__).resolve().parents[2]


def _setting(name: str) -> str | None:
    """From the environment first, then .env (the same order the service uses)."""
    if os.environ.get(name):
        return os.environ[name]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


def _test_url() -> str:
    url = _setting("TEST_DATABASE_URL")
    if not url:
        pytest.exit("Set TEST_DATABASE_URL to an empty PostgreSQL database for the database tests.", returncode=2)
    # These tests drop and recreate every SchoolSync table, so never point them at the service's database.
    if url == _setting("DATABASE_URL"):
        pytest.exit("TEST_DATABASE_URL is the same as DATABASE_URL. The database tests wipe their database, "
                    "so give them a separate one.", returncode=2)
    return url


TEST_URL = _test_url()


def _wipe(conn: psycopg.Connection) -> None:
    schemas = [r[0] for r in conn.execute(
        "SELECT nspname FROM pg_namespace WHERE nspname = 'clean' OR nspname LIKE 't\\_%'")]
    for s in schemas:
        conn.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(s)))
    conn.execute("DROP TABLE IF EXISTS activations, rejected_values, current_builds, builds, suggestions, "
                 "schema_versions, datasets, alembic_version, raw_records CASCADE")
    conn.execute("DROP FUNCTION IF EXISTS schema_versions_are_immutable()")


@pytest.fixture(scope="session")
def db_url() -> str:
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        _wipe(conn)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = type("opts", (), {"x": [f"url={TEST_URL}"]})()
    command.upgrade(cfg, "head")  # creates raw_records too, exactly as the seed loader would
    return TEST_URL


@pytest.fixture(scope="session")
def app(db_url):
    from app.config import Settings
    from app.main import create_app

    settings = Settings(database_url=db_url, tenants_file=ROOT / "seed" / "tenants.json", build_workers=2,
                        job_poll_seconds=0.05, db_pool_size=12)
    application = create_app(settings)
    with TestClient(application, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture()
def db(db_url):
    with psycopg.connect(db_url, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def gv(app):
    return Api(app, "green_valley")


@pytest.fixture()
def sr(app):
    return Api(app, "sunrise")


@pytest.fixture()
def make_dataset(db):
    def make(tenant: str, rows: list, name: str | None = None) -> str:
        name = name or f"t_{uuid.uuid4().hex[:12]}"
        data = []
        for i, r in enumerate(rows, 1):
            f, n, d = r if isinstance(r, tuple) else ("test.csv", i, r)
            data.append((tenant, name, f, n, Jsonb(d)))
        with db.cursor() as cur:
            cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                            "VALUES (%s, %s, %s, %s, %s)", data)
        return name

    return make
