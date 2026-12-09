"""Errors as application/problem+json (RFC 9457), request ids and JSON logs."""
from __future__ import annotations

import contextvars
import json
import logging
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM = "application/problem+json"
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
tenant_var: contextvars.ContextVar[str] = contextvars.ContextVar("tenant", default="-")
log = logging.getLogger("schoolsync")


class ProblemError(Exception):
    def __init__(self, status: int, code: str, title: str, detail: str, **extra):
        super().__init__(detail)
        self.status, self.code, self.title, self.detail, self.extra = status, code, title, detail, extra


def not_found(what: str = "resource") -> ProblemError:
    return ProblemError(404, "not_found", "Not found", f"No such {what}.")


def problem_response(status: int, code: str, title: str, detail: str, **extra) -> JSONResponse:
    body = {"type": f"/problems/{code}", "title": title, "status": status, "detail": detail,
            "request_id": request_id_var.get(), **extra}
    return JSONResponse(body, status_code=status, media_type=PROBLEM)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + "Z",
               "level": record.levelname, "msg": record.getMessage(), "request_id": request_id_var.get(),
               "tenant": tenant_var.get()}
        out.update(getattr(record, "fields", {}))
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("uvicorn.access").disabled = True     # our own access line carries the request id


_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _SAFE_ID.match(incoming) else uuid.uuid4().hex
        token_r, token_t = request_id_var.set(rid), tenant_var.set("-")
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        except Exception:                                          # last resort: never leak a stack trace
            log.exception("unhandled error")
            resp = problem_response(500, "internal_error", "Internal error",
                                    "Something went wrong. Quote the request id when you report it.")
            resp.headers["X-Request-ID"] = rid
            return resp
        finally:
            log.info("request", extra={"fields": {"method": request.method, "path": request.url.path,
                                                   "status": status,
                                                   "ms": round((time.perf_counter() - started) * 1000, 1)}})
            request_id_var.reset(token_r)
            tenant_var.reset(token_t)

    @app.exception_handler(ProblemError)
    async def _problem(_: Request, exc: ProblemError):
        return problem_response(exc.status, exc.code, exc.title, exc.detail, **exc.extra)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError):
        errors = exc.errors()
        parts = ["/".join(str(p) for p in e["loc"] if p != "body") + ": " + e["msg"] for e in errors[:5]]
        return problem_response(422, "invalid_request", "Invalid request", "; ".join(parts) or "Invalid request.")

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        titles = {404: "Not found", 405: "Method not allowed"}
        return problem_response(exc.status_code, {404: "not_found", 405: "method_not_allowed"}.get(
            exc.status_code, "http_error"), titles.get(exc.status_code, "Error"), str(exc.detail))
