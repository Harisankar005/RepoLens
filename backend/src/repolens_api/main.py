"""FastAPI application factory, lifecycle management, and request middleware."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from repolens_api.api.routes.graph import router as graph_router
from repolens_api.api.routes.health import router as health_router
from repolens_api.api.routes.jobs import router as jobs_router
from repolens_api.api.routes.repositories import router as repositories_router
from repolens_api.api.routes.retrieval import router as retrieval_router
from repolens_api.api.routes.system import router as system_router
from repolens_api.api.routes.webhooks import router as webhooks_router
from repolens_api.core.config import Settings, get_settings
from repolens_api.core.exceptions import register_exception_handlers
from repolens_api.core.logging import configure_logging, request_id_ctx
from repolens_api.db.session import Database
from repolens_api.worker.queue import RedisJobQueue

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a FastAPI instance for RepoLens."""
    resolved_settings = settings or get_settings()
    configure_logging(
        level=resolved_settings.log_level,
        log_format=resolved_settings.log_format,
    )

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "Starting RepoLens API",
            extra={
                "env": resolved_settings.env,
                "phase": resolved_settings.phase,
                "postgres_target": resolved_settings.database_target_label(),
                "redis_target": resolved_settings.redis_target_label(),
            },
        )
        yield
        queue: RedisJobQueue | None = getattr(fastapi_app.state, "job_queue", None)
        if queue is not None:
            await queue.aclose()
        db: Database | None = getattr(fastapi_app.state, "database", None)
        if db is not None:
            db.dispose()
        logger.info("Shutting down RepoLens API")

    app = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.version,
        description=(
            "RepoLens open-source AI codebase intelligence engine "
            "(Phase 5 Incremental Indexing, Webhooks & Production Hardening)."
        ),
        lifespan=lifespan,
    )

    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: resolved_settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_context_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid4().hex
        token = request_id_ctx.set(request_id)
        started = time.perf_counter()
        try:
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > resolved_settings.api_max_request_bytes:
                        resp = JSONResponse(
                            status_code=413,
                            content={
                                "error": {
                                    "code": "payload_too_large",
                                    "message": "Request payload exceeds configured size limit.",
                                    "request_id": request_id,
                                }
                            },
                        )
                        resp.headers["X-Request-ID"] = request_id
                        return resp
                except ValueError:
                    pass
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            logger.info(
                "HTTP request completed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": duration_ms,
                },
            )
            return response
        finally:
            request_id_ctx.reset(token)

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(system_router)
    app.include_router(repositories_router)
    app.include_router(graph_router)
    app.include_router(jobs_router)
    app.include_router(retrieval_router)
    app.include_router(webhooks_router)

    return app


app = create_app()
