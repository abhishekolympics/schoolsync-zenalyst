"""Clean tables: one typed table per build, named clean.b_<build id>.

Names from school files never become SQL identifiers here. Table names are built from our own integer
build id; column names are the column's `meaning`, which can only be one of a fixed list; both still go
through psycopg's sql.Identifier, which quotes them. Source column names are only ever dictionary keys in
Python, and every value is passed as a parameter.

Each clean table has: seq (the raw row's position in source_file, source_row order, used for paging),
raw_id, source_file, source_row, then one column per meaning.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg import sql

from app.rules.model import NUMERIC_TYPES, Column

PG_TYPES = {"text": "text", "integer": "bigint", "decimal": "numeric", "date": "date", "boolean": "boolean"}
FIXED_COLUMNS = ("seq", "raw_id", "source_file", "source_row")
_SAFE_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")


def table(build_id: int) -> sql.Identifier:
    if not isinstance(build_id, int):
        raise TypeError("build id must be an int")
    return sql.Identifier("clean", f"b_{build_id}")


def _ident(column: Column) -> sql.Identifier:
    return sql.Identifier(column.meaning)


def create_table(conn: psycopg.Connection, build_id: int, columns: Sequence[Column]) -> None:
    defs = [sql.SQL("seq bigint NOT NULL, raw_id bigint NOT NULL, source_file text NOT NULL, "
                    "source_row integer NOT NULL")]
    defs += [sql.SQL("{} {}").format(_ident(c), sql.SQL(PG_TYPES[c.type])) for c in columns]
    conn.execute(sql.SQL("CREATE TABLE {} ({})").format(table(build_id), sql.SQL(", ").join(defs)))


def copy_statement(build_id: int, columns: Sequence[Column]) -> sql.Composed:
    names = [sql.Identifier(n) for n in FIXED_COLUMNS] + [_ident(c) for c in columns]
    return sql.SQL("COPY {} ({}) FROM STDIN").format(table(build_id), sql.SQL(", ").join(names))


def reject_duplicate_ids(conn: psycopg.Connection, build_id: int, columns: Sequence[Column]) -> int:
    """Move rows whose ID repeats an earlier row's ID out of the clean table, set-based, in SQL.

    'Earlier' is lower seq (source_file, source_row order); IDs are compared as typed values, which is
    what the clean table will hold, so the unique index added afterwards always succeeds.
    """
    ids = [_ident(c) for c in columns if c.part_of_id]
    if not ids:
        return 0
    query = sql.SQL("""
        WITH repeats AS (
            SELECT seq FROM (
                SELECT seq, row_number() OVER (PARTITION BY {ids} ORDER BY seq) AS n FROM {t}
            ) ranked WHERE n > 1
        ), removed AS (
            DELETE FROM {t} USING repeats WHERE {t}.seq = repeats.seq
            RETURNING {t}.seq, {t}.source_file, {t}.source_row
        )
        INSERT INTO rejected_values (build_id, seq, source_file, source_row, column_name, value, reason)
        SELECT %s, seq, source_file, source_row, NULL, NULL, 'duplicate_id' FROM removed
    """).format(ids=sql.SQL(", ").join(ids), t=table(build_id))
    return conn.execute(query, (build_id,)).rowcount


def finish_table(conn: psycopg.Connection, build_id: int, columns: Sequence[Column]) -> None:
    t = table(build_id)
    conn.execute(sql.SQL("ALTER TABLE {} ADD PRIMARY KEY (seq)").format(t))
    ids = [_ident(c) for c in columns if c.part_of_id]
    if ids:
        conn.execute(sql.SQL("CREATE UNIQUE INDEX ON {} ({})").format(t, sql.SQL(", ").join(ids)))
    conn.execute(sql.SQL("CREATE INDEX ON {} (source_file, source_row)").format(t))
    conn.execute(sql.SQL("ANALYZE {}").format(t))


def count_rows(conn: psycopg.Connection, build_id: int) -> int:
    return conn.execute(sql.SQL("SELECT count(*) FROM {}").format(table(build_id))).fetchone()[0]


def drop_table(conn: psycopg.Connection, build_id: int) -> None:
    conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table(build_id)))


# -- the stable read place for dashboards (bonus) ------------------------------------------------------

def view_name(tenant: str, dataset: str) -> sql.Identifier:
    # Only datasets that passed the suggestion schema ever get a view; checked again here regardless.
    if not _SAFE_NAME.fullmatch(dataset) or not _SAFE_NAME.fullmatch(tenant):
        raise ValueError("unsafe view name")
    return sql.Identifier(f"t_{tenant}", dataset)


def point_view(conn: psycopg.Connection, tenant: str, dataset: str, build_id: int,
               columns: Sequence[Column]) -> None:
    """t_<tenant>.<dataset> always shows the active version. Replaced inside the caller's transaction:
    readers see the old definition or the new one, never a mix."""
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(f"t_{tenant}")))
    conn.execute(sql.SQL("DROP VIEW IF EXISTS {}").format(view_name(tenant, dataset)))
    cols = [sql.Identifier("source_file"), sql.Identifier("source_row")] + [_ident(c) for c in columns]
    conn.execute(sql.SQL("CREATE VIEW {} AS SELECT {} FROM {}").format(
        view_name(tenant, dataset), sql.SQL(", ").join(cols), table(build_id)))


# -- reading -----------------------------------------------------------------------------------------------

def read_rows(conn: psycopg.Connection, build_id: int, columns: Sequence[Column], after_seq: int,
              limit: int) -> list[tuple]:
    cols = [sql.Identifier("seq"), sql.Identifier("source_file"), sql.Identifier("source_row")]
    cols += [_ident(c) for c in columns]
    query = sql.SQL("SELECT {} FROM {} WHERE seq > %s ORDER BY seq LIMIT %s").format(
        sql.SQL(", ").join(cols), table(build_id))
    return conn.execute(query, (after_seq, limit)).fetchall()


def read_rejected(conn: psycopg.Connection, build_id: int, after: tuple[int, str], limit: int) -> list[tuple]:
    return conn.execute(
        "SELECT seq, source_file, source_row, column_name, value, reason FROM rejected_values "
        "WHERE build_id = %s AND (seq, coalesce(column_name, '')) > (%s, %s) "
        "ORDER BY seq, coalesce(column_name, '') LIMIT %s", (build_id, after[0], after[1], limit)).fetchall()


def join_stats(conn: psycopg.Connection, left_build: int, left: Column, right_build: int,
               right: Column) -> tuple:
    """All the numbers for a join check in one statement. Empty values (NULL) never match."""
    query = sql.SQL("""
        WITH l AS (SELECT {lc} AS v FROM {lt}),
             r AS (SELECT {rc} AS v, count(*) AS n FROM {rt} WHERE {rc} IS NOT NULL GROUP BY {rc})
        SELECT
            (SELECT count(*) FROM l),
            (SELECT count(*) FROM {rt}),
            NOT EXISTS (SELECT 1 FROM l WHERE v IS NOT NULL GROUP BY v HAVING count(*) > 1),
            NOT EXISTS (SELECT 1 FROM r WHERE n > 1),
            (SELECT count(*) FROM l WHERE v IS NOT NULL),
            (SELECT count(*) FROM l JOIN r ON l.v = r.v),
            EXISTS (SELECT 1 FROM l JOIN r ON l.v = r.v WHERE r.n > 1)
    """).format(lc=_ident(left), lt=table(left_build), rc=_ident(right), rt=table(right_build))
    return conn.execute(query).fetchone()


def compare_builds(conn: psycopg.Connection, old_build: int, old_cols: Sequence[Column], new_build: int,
                   new_cols: Sequence[Column]) -> dict[str, Any]:
    """What activating new_build in place of old_build would change.

    Rows are matched by (source_file, source_row), which survives the seed loader replacing a file.
    Returns rows the old build loaded that the new one doesn't, and every number column (same meaning in
    both) whose total over the rows both loaded differs.
    """
    lost = conn.execute(sql.SQL(
        "SELECT count(*) FROM {o} o WHERE NOT EXISTS "
        "(SELECT 1 FROM {n} n WHERE n.source_file = o.source_file AND n.source_row = o.source_row)").format(
        o=table(old_build), n=table(new_build))).fetchone()[0]
    new_by_meaning = {c.meaning: c for c in new_cols}
    shared = [c for c in old_cols if c.type in NUMERIC_TYPES and c.meaning in new_by_meaning
              and new_by_meaning[c.meaning].type in NUMERIC_TYPES]
    changed: list[str] = []
    if shared:
        sums = sql.SQL(", ").join(
            sql.SQL("sum(o.{c}) IS NOT DISTINCT FROM sum(n.{c})").format(c=_ident(c)) for c in shared)
        same = conn.execute(sql.SQL(
            "SELECT {sums} FROM {o} o JOIN {n} n ON n.source_file = o.source_file AND n.source_row = o.source_row"
        ).format(sums=sums, o=table(old_build), n=table(new_build))).fetchone()
        changed = [c.meaning for c, ok in zip(shared, same, strict=True) if not ok]
    return {"rows_lost": lost, "totals_changed": changed}
