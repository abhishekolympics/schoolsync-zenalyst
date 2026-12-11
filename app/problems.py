"""Errors as application/problem+json (RFC 9457): type, title, status, detail, plus extensions.

Every `type` ends with a short code (not_found, not_built, invalid_suggestion, ...) that clients can match.
Unexpected errors are logged with their stack trace by the request middleware (app/logs.py) and answered
with internal_error_response(): a generic 500 with the request ID, never the trace.
"""
from __future__ import annotations

import logging
from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_JSON = "application/problem+json"
TYPE_PREFIX = "urn:schoolsync:problem:"


class Problem(Exception):
    def __init__(self, status: int, code: str, title: str, detail: str, headers: dict[str, str] | None = None,
                 **extensions: Any) -> None:
        super().__init__(detail)
        self.status, self.code, self.title, self.detail = status, code, title, detail
        self.headers = headers
        self.extensions = extensions


def not_found(detail: str = "Nothing exists at this address for your API key.") -> Problem:
    # The same answer whether the thing is missing or belongs to another school group: no 403, no hint.
    return Problem(404, "not_found", "Not found", detail)


def unauthorized(detail: str) -> Problem:
    return Problem(401, "unauthorized", "Missing or unknown API key", detail,
                   headers={"WWW-Authenticate": 'ApiKey header="X-Api-Key"'})


def unprocessable(code: str, detail: str, **extensions: Any) -> Problem:
    return Problem(422, code, "The request can't be processed", detail, **extensions)


def conflict(code: str, title: str, detail: str, **extensions: Any) -> Problem:
    return Problem(409, code, title, detail, **extensions)


def problem_response(status: int, code: str, title: str, detail: str, request: Request | None = None,
                     headers: dict[str, str] | None = None, **extensions: Any) -> JSONResponse:
    body: dict[str, Any] = {"type": TYPE_PREFIX + code, "title": title, "status": status, "detail": detail}
    if request is not None:
        body["instance"] = request.url.path
        body["request_id"] = request.scope.get("state", {}).get("request_id")
    body.update(extensions)
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers)


def _validation_detail(exc: RequestValidationError) -> tuple[str, list[dict[str, str]]]:
    errors = []
    for err in exc.errors():
        loc = [str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path", "header")]
        errors.append({"field": ".".join(loc) or "(request)", "message": err.get("msg", "invalid value")})
    first = errors[0] if errors else {"field": "(request)", "message": "invalid request"}
    more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
    return f"{first['field']}: {first['message']}{more}", errors


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def _problem(request: Request, exc: Problem) -> JSONResponse:
        return problem_response(exc.status, exc.code, exc.title, exc.detail, request, exc.headers, **exc.extensions)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        detail, errors = _validation_detail(exc)
        return problem_response(422, "invalid_request", "The request is not valid", detail, request, errors=errors)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return problem_response(404, "not_found", "Not found", "There is no such endpoint.", request)
        if exc.status_code == 405:
            return problem_response(405, "method_not_allowed", "Method not allowed",
                                    f"{request.method} is not allowed here.", request, dict(exc.headers or {}))
        return problem_response(exc.status_code, "http_error", "Request failed", str(exc.detail), request)

    @app.exception_handler(psycopg.errors.QueryCanceled)
    async def _timeout(request: Request, exc: psycopg.errors.QueryCanceled) -> JSONResponse:
        # statement_timeout on the API pool (app/db/pool.py). The statement's transaction was rolled back.
        logging.getLogger("schoolsync.errors").warning("database statement cancelled: took too long",
                                                       extra={"method": request.method, "path": request.url.path})
        return problem_response(503, "timeout", "The request took too long",
                                "A database query ran longer than the service allows and was stopped. Nothing "
                                "was changed. Try again; if it keeps happening, quote the request_id.",
                                request, {"Retry-After": "5"})


def internal_error_response(scope: dict[str, Any]) -> JSONResponse:
    return problem_response(500, "internal_error", "Something went wrong on our side",
                            "The error was logged. Quote the request_id if you contact support.", Request(scope))
