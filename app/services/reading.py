"""Reading clean rows, rejected values and join checks, always from one complete build.

Each read runs in a transaction that holds the version's build pointer FOR SHARE, so a build finishing
at the same moment can't drop the table mid-read, and one answer never mixes two builds or versions.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

from app.db import builds, clean, raw, registry
from app.db.registry import SavedVersion
from app.problems import conflict, not_found, unprocessable
from app.rules.joins import JoinStats, assess_join
from app.tenancy import Tenant


def resolve_version(conn: psycopg.Connection, tenant: Tenant, dataset: str, version: int | None) -> SavedVersion:
    """The version asked for or, without one, the active version, else the highest version with a build."""
    if version is None:
        version = registry.active_version(conn, tenant.id, dataset) or builds.latest_built_version(
            conn, tenant.id, dataset)
        if version is None:
            if registry.latest_version(conn, tenant.id, dataset) is None and not raw.dataset_exists(
                    conn, tenant.id, dataset):
                raise not_found(f"There is no dataset {dataset!r} in your school group.")
            raise not_built(dataset, None)
    saved = registry.get_version(conn, tenant.id, dataset, version)
    if saved is None:
        raise not_found(f"Dataset {dataset!r} has no version {version} in your school group.")
    return saved


def not_built(dataset: str, version: int | None) -> Exception:
    what = f"version {version} of {dataset!r}" if version is not None else f"any version of {dataset!r}"
    return conflict("not_built", "Not built yet",
                    f"There is no completed build of {what}. Start one with POST /datasets/{dataset}/builds.")


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and value.as_tuple().exponent >= 0 else float(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def read_rows(pool: ConnectionPool, tenant: Tenant, dataset: str, version: int | None, after_seq: int,
              limit: int) -> tuple[SavedVersion, list[dict[str, Any]], int | None]:
    with pool.connection() as conn, conn.transaction():
        saved = resolve_version(conn, tenant, dataset, version)
        build = builds.current_build(conn, tenant.id, dataset, saved.version, lock="share")
        if build is None:
            raise not_built(dataset, saved.version)
        rows = clean.read_rows(conn, build.build_id, saved.columns, after_seq, limit + 1)
    names = [c.meaning for c in saved.columns]
    out = [{"source_file": r[1], "source_row": r[2], **{n: _json_value(v) for n, v in zip(names, r[3:], strict=True)}}
           for r in rows[:limit]]
    next_seq = rows[limit - 1][0] if len(rows) > limit else None
    return saved, out, next_seq


def read_rejected(pool: ConnectionPool, tenant: Tenant, dataset: str, version: int, after: tuple[int, str],
                  limit: int) -> tuple[list[dict[str, Any]], tuple[int, str] | None]:
    with pool.connection() as conn, conn.transaction():
        saved = resolve_version(conn, tenant, dataset, version)
        build = builds.current_build(conn, tenant.id, dataset, saved.version, lock="share")
        if build is None:
            raise not_built(dataset, saved.version)
        rows = clean.read_rejected(conn, build.build_id, after, limit + 1)
    items = [{"source_file": f, "source_row": r, "column": c, "value": v, "reason": reason}
             for _, f, r, c, v, reason in rows[:limit]]
    nxt = (rows[limit - 1][0], rows[limit - 1][3] or "") if len(rows) > limit else None
    return items, nxt


def check_join(pool: ConnectionPool, tenant: Tenant, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    with pool.connection() as conn, conn.transaction():
        sides = []
        for label, side in (("left", left), ("right", right)):
            saved = resolve_version(conn, tenant, side["dataset"], side.get("version"))
            column = next((c for c in saved.columns if c.meaning == side["column"]), None)
            if column is None:
                raise unprocessable("column_not_in_version",
                                    f"The {label} side: version {saved.version} of {side['dataset']!r} has no column "
                                    f"with meaning {side['column']!r}.")
            sides.append((side["dataset"], saved, column))
        (ld, lv, lc), (rd, rv, rc) = sides
        if lc.type != rc.type:
            raise unprocessable("type_mismatch", f"The columns have different types ({lc.type} on the left, "
                                                 f"{rc.type} on the right), so their values can't be compared.")
        builds_found = []
        for d, v in ((ld, lv), (rd, rv)):
            b = builds.current_build(conn, tenant.id, d, v.version, lock="share")
            if b is None:
                raise not_built(d, v.version)
            builds_found.append(b.build_id)
        stats = JoinStats(*clean.join_stats(conn, builds_found[0], lc, builds_found[1], rc))
    return assess_join(stats)
