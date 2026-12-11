"""Reading raw_records (owned by the seed loader; this service never writes to it).

Rows are streamed with a server-side cursor in source_file, source_row order, which the loader's index
(tenant_id, dataset, source_file, source_row) serves directly. Every query is parameterised.
"""
from __future__ import annotations

from collections.abc import Iterator

import psycopg

from app.rules.model import RawRow

STREAM_BATCH = 5000
_ORDERED_ROWS = """
    SELECT id, source_file, source_row, row_data
    FROM raw_records
    WHERE tenant_id = %s AND dataset = %s
    ORDER BY source_file, source_row, id
"""


def dataset_exists(conn: psycopg.Connection, tenant: str, dataset: str) -> bool:
    row = conn.execute("SELECT 1 FROM raw_records WHERE tenant_id = %s AND dataset = %s LIMIT 1",
                       (tenant, dataset)).fetchone()
    return row is not None


def watermark(conn: psycopg.Connection, tenant: str, dataset: str) -> tuple[int, int]:
    """(row count, highest id): if either moves, new raw rows have arrived since a build."""
    count, max_id = conn.execute(
        "SELECT count(*), coalesce(max(id), 0) FROM raw_records WHERE tenant_id = %s AND dataset = %s",
        (tenant, dataset)).fetchone()
    return count, max_id


def stream_rows(conn: psycopg.Connection, tenant: str, dataset: str) -> Iterator[tuple[int, RawRow]]:
    """Yield (raw id, RawRow) in order. Must be called inside a transaction (server-side cursor)."""
    with conn.cursor(name="raw_rows") as cur:
        cur.itersize = STREAM_BATCH
        cur.execute(_ORDERED_ROWS, (tenant, dataset))
        for raw_id, source_file, source_row, data in cur:
            yield raw_id, RawRow(source_file, source_row, data)


def read_rows(conn: psycopg.Connection, tenant: str, dataset: str) -> Iterator[RawRow]:
    """Yield every raw row of a dataset, in order, from one consistent snapshot."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for _, row in stream_rows(conn, tenant, dataset):
            yield row
