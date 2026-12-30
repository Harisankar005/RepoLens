"""Domain exception hierarchy and structured FastAPI error handlers."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from repolens_api.core.logging import request_id_ctx

logger = logging.getLogger(__name__)

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z\-_]{16,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"(?i)(x-goog-api-key['\":\s=]+)[^\s,;'\"]+"),
    re.compile(r"(?i)(api[_-]?key['\":\s=]+)[^\s,;'\"]+"),
)


def sanitize_error_message(message: str, secrets: Sequence[str] = ()) -> str:
    """Redact API keys, tokens, and header secrets from provider error messages."""
    sanitized = message
    for secret in secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx == 0:
            sanitized = pattern.sub("[REDACTED_KEY]", sanitized)
        else:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
    return sanitized


class RepoLensError(Exception):
    """Base application error carrying a stable machine-readable code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "internal_error",
        status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details


class ValidationError(RepoLensError):
    """Raised when user input fails domain validation or security policy."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "validation_error",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=422,
            details=details,
        )


class NotFoundError(RepoLensError):
    """Raised when a requested resource does not exist."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "not_found",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_404_NOT_FOUND,
            details=details,
        )


class ConflictError(RepoLensError):
    """Raised when a request conflicts with current resource or job state."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "conflict",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_409_CONFLICT,
            details=details,
        )


class StaleAttemptError(ConflictError):
    """Raised when a worker attempt no longer owns the active indexing job."""

    def __init__(
        self,
        message: str = "Indexing job attempt ownership has been lost or superseded.",
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code="stale_job_attempt",
            details=details,
        )


class EmbeddingNotReadyError(ConflictError):
    """Raised when vector search or RAG is requested before compatible embeddings are ready."""

    def __init__(
        self,
        message: str = "Compatible embeddings are not ready for this repository snapshot.",
        *,
        code: str = "embedding_not_ready",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            details=details,
        )


class BudgetExceededError(RepoLensError):
    """Raised when an operation would exceed configured provider request or cost limits."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "embedding_budget_exceeded",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            details=details,
        )


class ProviderError(RepoLensError):
    """Raised when an external AI provider fails, times out, or is unconfigured."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_error",
        status_code: int = status.HTTP_502_BAD_GATEWAY,
        retryable: bool = False,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status_code,
            details=details,
        )
        self.retryable = retryable


def register_exception_handlers(app: FastAPI) -> None:
    """Attach structured JSON exception handlers to the FastAPI application."""

    @app.exception_handler(RepoLensError)
    async def handle_repolens_error(_request: Request, exc: RepoLensError) -> JSONResponse:
        error_payload: dict[str, object] = {
            "code": exc.code,
            "message": exc.message,
            "request_id": request_id_ctx.get(),
        }
        if exc.details:
            error_payload["details"] = exc.details
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error_payload},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "Unhandled server exception",
            extra={"path": request.url.path, "method": request.method},
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "internal_server_error",
                    "message": "An unexpected internal error occurred.",
                    "request_id": request_id_ctx.get(),
                }
            },
        )
