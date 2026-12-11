"""The SchoolSync service: `uvicorn --factory app.main:create_app` (see `make run`)."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request

from app.api import routes
from app.config import Settings, get_settings
from app.db.pool import migrations_applied, open_pool
from app.logs import RequestContextMiddleware, configure_logging
from app.problems import install_handlers
from app.services.builder import BuildWorker
from app.tenancy import TenantRegistry, current_tenant

log = logging.getLogger("schoolsync")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # API requests are short, so their connections carry time limits (see app/db/pool.py).
        pool = open_pool(settings.database_url, settings.db_pool_size,
                         statement_timeout_ms=settings.statement_timeout_ms,
                         idle_in_transaction_timeout_ms=settings.idle_in_transaction_timeout_ms)
        if not migrations_applied(pool):
            pool.close()
            raise RuntimeError("The database has no SchoolSync tables yet. Run `make migrate` first.")
        # Builds get their own connections (each holds a reader, a writer and a side connection), so a busy
        # build queue can never leave API requests waiting for a connection. No time limits here: a build
        # streams a whole dataset by design, and a stuck one is caught by its heartbeat instead.
        worker_pool = open_pool(settings.database_url, 3 * settings.build_workers + 1)
        worker = BuildWorker(worker_pool, settings.build_workers, settings.job_poll_seconds,
                             settings.stale_job_seconds)
        worker.start()
        app.state.pool, app.state.worker = pool, worker
        log.info("service started", extra={"build_workers": settings.build_workers})
        try:
            yield
        finally:
            worker.stop()
            worker_pool.close()
            pool.close()
            log.info("service stopped")

    app = FastAPI(title="SchoolSync schema registry and clean-table service", version="1.0.0", lifespan=lifespan)
    app.state.tenants = TenantRegistry.from_file(settings.tenants_file)
    install_handlers(app)
    app.add_middleware(RequestContextMiddleware)

    # The school-group check is a dependency of the whole router: no tenant route can exist without it.
    tenant_api = APIRouter(prefix="/v1/tenants/{tenant}", dependencies=[Depends(current_tenant)])
    tenant_api.include_router(routes.router)
    app.include_router(tenant_api)

    @app.get("/healthz", include_in_schema=False)
    def healthz(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    return app
