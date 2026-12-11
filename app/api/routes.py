"""HTTP endpoints. Thin: parse and validate, call a service, shape the response.

Every route here is mounted under /v1/tenants/{tenant} with the current_tenant dependency (see main.py),
and each handler receives the Tenant from it rather than reading the path.
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool

from app.api import pagination
from app.api.schemas import ApprovalIn, BuildIn, JoinIn, SuggestionIn
from app.db import builds, raw, registry
from app.problems import not_found, unprocessable
from app.services import activation, reading, suggestions
from app.services.builder import enqueue
from app.tenancy import Tenant, current_tenant

router = APIRouter()
TenantDep = Depends(current_tenant)


def _pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


def _version_number(value: str, dataset: str) -> int:
    if not value.isascii() or not value.isdigit() or len(value) > 9:
        raise not_found(f"Dataset {dataset!r} has no version {value!r} in your school group.")
    return int(value)


# -- suggestions -----------------------------------------------------------------------------------------

@router.post("/suggestions", status_code=201)
def create_suggestion(body: SuggestionIn, request: Request, tenant: Tenant = TenantDep) -> JSONResponse:
    if body.tenant_id is not None and body.tenant_id != tenant.id:
        raise unprocessable("tenant_mismatch", "tenant_id in the body doesn't match the school group in the path.")
    result = suggestions.submit(_pool(request), tenant, body.dataset, [c.to_column() for c in body.columns],
                                [c.model_dump(exclude_none=True) for c in body.columns])
    return JSONResponse(result, status_code=201)


@router.get("/suggestions/{suggestion_id}")
def get_suggestion(suggestion_id: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    return suggestions.get(_pool(request), tenant, suggestion_id)


@router.post("/suggestions/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: str, body: ApprovalIn, request: Request,
                       tenant: Tenant = TenantDep) -> dict[str, Any]:
    return suggestions.approve(_pool(request), tenant, suggestion_id, [c.changes() for c in body.columns],
                               body.approved_by)


# -- versions ---------------------------------------------------------------------------------------------

@router.get("/datasets/{dataset}/versions")
def list_versions(dataset: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    with _pool(request).connection() as conn:
        versions = registry.list_versions(conn, tenant.id, dataset)
        if not versions and not raw.dataset_exists(conn, tenant.id, dataset):
            raise not_found(f"There is no dataset {dataset!r} in your school group.")
    return {"dataset": dataset, "versions": versions}


@router.get("/datasets/{dataset}/versions/{version}")
def get_version(dataset: str, version: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    number = _version_number(version, dataset)
    with _pool(request).connection() as conn:
        saved = registry.get_version(conn, tenant.id, dataset, number)
    if saved is None:
        raise not_found(f"Dataset {dataset!r} has no version {number} in your school group.")
    return saved.to_dict()


# -- builds -----------------------------------------------------------------------------------------------

@router.post("/datasets/{dataset}/builds", status_code=202)
def start_build(dataset: str, body: BuildIn, request: Request, tenant: Tenant = TenantDep) -> JSONResponse:
    job_id = enqueue(_pool(request), request.app.state.worker, tenant, dataset, body.version,
                     request.scope["state"].get("request_id"))
    return JSONResponse({"job_id": job_id}, status_code=202,
                        headers={"Location": f"/v1/tenants/{tenant.id}/jobs/{job_id}"})


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    try:
        parsed = uuid.UUID(job_id)
    except ValueError:
        raise not_found("No such job in your school group.") from None
    with _pool(request).connection() as conn:
        job = builds.get_job(conn, tenant.id, parsed)
    if job is None:
        raise not_found("No such job in your school group.")
    return job


# -- reading ----------------------------------------------------------------------------------------------

@router.get("/datasets/{dataset}/rows")
def get_rows(dataset: str, request: Request, version: int | None = Query(default=None, ge=1),
             limit: int = Query(default=100, ge=1, le=1000), cursor: str | None = Query(default=None),
             tenant: Tenant = TenantDep) -> dict[str, Any]:
    after = 0
    if cursor:
        pos = pagination.decode(cursor, "rows", dataset)
        if version is not None and version != pos["v"]:
            raise unprocessable("invalid_cursor", "This cursor belongs to another version of the dataset.")
        version, after = pos["v"], pos["s"]
    saved, rows, next_seq = reading.read_rows(_pool(request), tenant, dataset, version, after, limit)
    next_cursor = None if next_seq is None else pagination.encode(
        {"k": "rows", "d": dataset, "v": saved.version, "s": next_seq})
    return {"dataset": dataset, "version": saved.version, "rows": rows, "next_cursor": next_cursor}


@router.get("/datasets/{dataset}/rejected")
def get_rejected(dataset: str, request: Request, version: int = Query(ge=1),
                 limit: int = Query(default=100, ge=1, le=1000), cursor: str | None = Query(default=None),
                 tenant: Tenant = TenantDep) -> dict[str, Any]:
    after: tuple[int, str] = (0, "")
    if cursor:
        pos = pagination.decode(cursor, "rejected", dataset)
        if pos["v"] != version:
            raise unprocessable("invalid_cursor", "This cursor belongs to another version of the dataset.")
        after = (pos["s"], pos["c"])
    items, nxt = reading.read_rejected(_pool(request), tenant, dataset, version, after, limit)
    next_cursor = None if nxt is None else pagination.encode(
        {"k": "rejected", "d": dataset, "v": version, "s": nxt[0], "c": nxt[1]})
    return {"dataset": dataset, "version": version, "items": items, "next_cursor": next_cursor}


@router.post("/joins/check")
def check_join(body: JoinIn, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    return reading.check_join(_pool(request), tenant, body.left.model_dump(), body.right.model_dump())


# -- activation (bonus) ---------------------------------------------------------------------------------

@router.post("/datasets/{dataset}/versions/{version}/activate")
def activate_version(dataset: str, version: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    return activation.activate(_pool(request), tenant, dataset, _version_number(version, dataset),
                               request.scope["state"].get("request_id"))


@router.post("/datasets/{dataset}/versions/{version}/rollback")
def rollback_version(dataset: str, version: str, request: Request, tenant: Tenant = TenantDep) -> dict[str, Any]:
    return activation.rollback(_pool(request), tenant, dataset, _version_number(version, dataset))
