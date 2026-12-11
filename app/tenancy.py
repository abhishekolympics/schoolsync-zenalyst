"""Which school group is calling. Enforced once, as a router dependency, for every /v1/tenants/{tenant} path.

Handlers never read the tenant from the path: they receive a Tenant from this dependency, and every
database function takes that Tenant, so no query can be written without the school group in it.
"""
from __future__ import annotations

import hmac
import json
import re
from dataclasses import dataclass
from pathlib import Path

from fastapi import Header, Request
from fastapi import Path as PathParam

from app.logs import tenant_var
from app.problems import not_found, unauthorized

_TENANT_ID = re.compile(r"[a-z][a-z0-9_]{0,40}")


@dataclass(frozen=True, slots=True)
class Tenant:
    id: str


class TenantRegistry:
    def __init__(self, keys: dict[str, str]) -> None:
        for tenant in keys.values():
            if not _TENANT_ID.fullmatch(tenant):
                raise ValueError(f"invalid school group id in tenants file: {tenant!r}")
        self._keys = dict(keys)

    @classmethod
    def from_file(cls, path: Path) -> TenantRegistry:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def tenant_for_key(self, key: str | None) -> str | None:
        if not key:
            return None
        found = None
        for known, tenant in self._keys.items():  # compare every key in constant time
            if hmac.compare_digest(known.encode(), key.encode()):
                found = tenant
        return found


async def current_tenant(
    request: Request,
    tenant: str = PathParam(description="school group"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> Tenant:
    registry: TenantRegistry = request.app.state.tenants
    key_tenant = registry.tenant_for_key(x_api_key)
    if key_tenant is None:
        raise unauthorized("Send a valid API key for your school group in the X-Api-Key header.")
    if key_tenant != tenant:
        raise not_found()  # never 403: that would confirm the other school group's data exists
    request.scope.setdefault("state", {})["tenant"] = key_tenant
    tenant_var.set(key_tenant)  # async dependency: runs in the request's own context, so logs see it
    return Tenant(key_tenant)
