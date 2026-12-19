"""FastAPI application entry point."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.modules.decide.router import router as decide_router
from app.modules.gov.router import router as gov_router


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Nexus SCM 企业供应链 API",
        version="2026.12.20",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "X-Org-Id", "Idempotency-Key", "X-Trace-Id", "Content-Type"],
        )

    @app.middleware("http")
    async def trace_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get(settings.trace_header)
        trace_id = incoming if incoming and len(incoming) <= 128 else f"tr-{uuid.uuid4().hex[:16]}"
        request.state.trace_id = trace_id
        response = await call_next(request)
        response.headers[settings.trace_header] = trace_id
        return response

    register_error_handlers(app)

    @app.get("/api/health", include_in_schema=False)
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(gov_router, prefix="/api")
    app.include_router(decide_router, prefix="/api")

    if settings.oidc_dev_mode:
        from app.modules.gov.dev_auth import router as dev_auth_router

        app.include_router(dev_auth_router, prefix="/api")

    return app


app = create_app()
