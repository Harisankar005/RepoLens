"""Liveness (/health) and dependency readiness (/ready) endpoints."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from repolens_api.core.config import Settings, get_settings
from repolens_api.infrastructure.postgres import DependencyCheckResult, check_postgres_readiness
from repolens_api.infrastructure.redis import check_redis_readiness

router = APIRouter(tags=["health"])


class LivenessResponse(BaseModel):
    """Response payload for process liveness."""

    status: Literal["ok"]
    service: str
    version: str
    phase: str
    timestamp: datetime


class ReadinessResponse(BaseModel):
    """Response payload for infrastructure dependency readiness."""

    status: Literal["ready", "not_ready"]
    service: str
    version: str
    timestamp: datetime
    checks: dict[str, DependencyCheckResult]


@router.get(
    "/health",
    response_model=LivenessResponse,
    summary="Process liveness probe",
)
async def health_check(settings: Settings = Depends(get_settings)) -> LivenessResponse:
    """Confirm the FastAPI process and event loop are responsive."""
    return LivenessResponse(
        status="ok",
        service=settings.app_name,
        version=settings.version,
        phase=settings.phase,
        timestamp=datetime.now(UTC),
    )


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ReadinessResponse,
            "description": "One or more required dependencies are unavailable.",
        }
    },
    summary="Dependency readiness probe",
)
async def readiness_check(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> ReadinessResponse:
    """Verify PostgreSQL (with pgvector) and Redis are reachable and operational."""
    postgres_result, redis_result = await asyncio.gather(
        check_postgres_readiness(
            settings.database_url.get_secret_value(),
            timeout_seconds=settings.db_connect_timeout_seconds,
        ),
        check_redis_readiness(
            settings.redis_url.get_secret_value(),
            timeout_seconds=settings.redis_connect_timeout_seconds,
        ),
    )

    all_ready = postgres_result.status == "ok" and redis_result.status == "ok"
    if not all_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if all_ready else "not_ready",
        service=settings.app_name,
        version=settings.version,
        timestamp=datetime.now(UTC),
        checks={
            "postgres": postgres_result,
            "redis": redis_result,
        },
    )
