"""Connection pool. Connections are in autocommit mode; every multi-statement unit of work is an
explicit `with conn.transaction():` block, so where each transaction starts and ends is visible in the code.

Each pool sets PostgreSQL's own time limits on its connections when it opens them:
- statement_timeout: a statement that runs longer is cancelled (QueryCanceled; the API answers 503).
- idle_in_transaction_session_timeout: a transaction left open and idle that long is ended, so its locks
  can't be held forever by a stuck request.
0 means no limit. The limits are session settings, and nothing in the service changes them at session level:
a build lifts them for its own transactions only (SET LOCAL, see app/services/builder.py)."""
from __future__ import annotations

from collections.abc import Callable

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool, PoolTimeout


def open_pool(database_url: str, max_size: int, *, statement_timeout_ms: int = 0,
              idle_in_transaction_timeout_ms: int = 0) -> ConnectionPool:
    pool = ConnectionPool(
        database_url,
        min_size=1,
        max_size=max_size,
        kwargs={"autocommit": True, "application_name": "schoolsync"},
        configure=_time_limits(statement_timeout_ms, idle_in_transaction_timeout_ms),
        open=False,
    )
    try:
        pool.open(wait=True, timeout=15)
    except PoolTimeout:
        pool.close()
        raise RuntimeError(f"Can't connect to PostgreSQL at {_where(database_url)} within 15 seconds. Check "
                           f"DATABASE_URL and that the server is running.") from None
    return pool


def _time_limits(statement_ms: int, idle_ms: int) -> Callable[[psycopg.Connection], None]:
    """Runs once on every new connection (autocommit, so the settings last for the whole session)."""
    def configure(conn: psycopg.Connection) -> None:
        conn.execute("SELECT set_config('statement_timeout', %s, false), "
                     "set_config('idle_in_transaction_session_timeout', %s, false)",
                     (str(statement_ms), str(idle_ms)))
    return configure


def _where(database_url: str) -> str:
    """host:port/dbname from the URL, never the password."""
    try:
        info = conninfo_to_dict(database_url)
    except psycopg.ProgrammingError:  # not a URL psycopg can parse
        return "DATABASE_URL"
    return f"{info.get('host', 'localhost')}:{info.get('port', '5432')}/{info.get('dbname', '')}"


def migrations_applied(pool: ConnectionPool) -> bool:
    with pool.connection() as conn:
        row = conn.execute("SELECT to_regclass('public.alembic_version') IS NOT NULL").fetchone()
        if not row or not row[0]:
            return False
        return conn.execute("SELECT count(*) FROM alembic_version").fetchone()[0] > 0
