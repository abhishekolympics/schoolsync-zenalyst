"""JSON logs, one object per line, each carrying the request ID and the school group.

The request ID comes from an X-Request-ID header when it looks safe, otherwise it is generated, and is
returned on every response so a person can quote it when something goes wrong.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
import uuid
from typing import Any

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
tenant_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("tenant", default=None)

_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_STANDARD_ATTRS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
            "tenant": tenant_var.get(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)  # logs only; never in responses
        return json.dumps(out, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True  # replaced by the request log below


class RequestContextMiddleware:
    """Pure ASGI middleware: sets the request ID, times the request, writes one access log line.

    It is also where unexpected errors end: they are logged here, with the request ID and school group
    still set, and answered with a problem+json 500 that carries no stack trace. (Left to Starlette's
    outermost error middleware, the 500 would lose the X-Request-ID header and the log its request ID.)
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self.log = logging.getLogger("schoolsync.request")
        self.errors = logging.getLogger("schoolsync.errors")

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _SAFE_REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)
        tenant_token = tenant_var.set(None)
        status = {"code": 500, "started": False}
        started = time.perf_counter()

        async def send_with_id(message: dict) -> None:
            if message["type"] == "http.response.start":
                status["code"], status["started"] = message["status"], True
                message.setdefault("headers", []).append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            tenant_var.set(scope["state"].get("tenant"))
            self.errors.exception("unhandled error", extra={"method": scope["method"], "path": scope["path"]})
            if status["started"]:  # part of a response already went out; all we can do is end it
                raise
            from app.problems import internal_error_response  # imported late: problems imports nothing of ours
            await internal_error_response(scope)(scope, receive, send_with_id)
        finally:
            tenant_var.set(scope["state"].get("tenant"))
            self.log.info("request", extra={
                "method": scope["method"], "path": scope["path"], "status": status["code"],
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            })
            tenant_var.reset(tenant_token)
            request_id_var.reset(token)
