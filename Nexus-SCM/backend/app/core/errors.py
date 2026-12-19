"""Uniform error envelope matching components.schemas.Problem."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class DomainError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        field: str | None = None,
        current_version: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.field = field
        self.current_version = current_version
        self.headers = headers or {}


def problem_body(
    request: Request,
    *,
    code: str,
    message: str,
    retryable: bool,
    field: str | None = None,
    current_version: int | None = None,
) -> dict[str, Any]:
    trace = getattr(request.state, "trace_id", None) or request.headers.get("X-Trace-Id") or "tr-unknown"
    body: dict[str, Any] = {"code": code, "message": message, "trace": trace, "retryable": retryable}
    if field is not None:
        body["field"] = field
    if current_version is not None:
        body["current_version"] = current_version
    return body


_STATUS_DEFAULTS: dict[int, tuple[str, str, bool]] = {
    400: ("BAD_INPUT", "参数格式错误", False),
    401: ("AUTH_REQUIRED", "凭证失效", False),
    403: ("DENIED", "动作或字段无权", False),
    404: ("NOT_VISIBLE", "对象不存在或不可见", False),
    409: ("CONFLICT", "版本、状态或幂等冲突", False),
    422: ("RULE_FAILED", "业务前提未满足", False),
    429: ("RATE_LIMIT", "请求过快", True),
    503: ("UNAVAILABLE", "依赖不可用", True),
}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=problem_body(
                request,
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                field=exc.field,
                current_version=exc.current_version,
            ),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = [str(part) for part in first.get("loc", []) if part not in ("body", "query", "header")]
        return JSONResponse(
            status_code=400,
            content=problem_body(
                request,
                code="BAD_INPUT",
                message="参数格式错误",
                retryable=False,
                field=".".join(location) or None,
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message, retryable = _STATUS_DEFAULTS.get(
            exc.status_code, ("HTTP_ERROR", str(exc.detail), exc.status_code >= 500)
        )
        body = problem_body(request, code=code, message=message, retryable=retryable)
        body_headers = {"Retry-After": "1"} if exc.status_code in (429, 503) else {}
        return JSONResponse(status_code=exc.status_code, content=body, headers=body_headers)
