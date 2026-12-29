"""Live integration tests against PostgreSQL (pgvector) and Redis.

Skipped unless RUN_INTEGRATION_TESTS=1 is set in the environment.
"""

from __future__ import annotations

import os

import pytest

from repolens_api.core.config import Settings
from repolens_api.infrastructure.postgres import check_postgres_readiness
from repolens_api.infrastructure.redis import check_redis_readiness

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with running Postgres and Redis to execute.",
    ),
]


@pytest.mark.asyncio
async def test_live_postgres_pgvector_readiness() -> None:
    settings = Settings()
    result = await check_postgres_readiness(
        settings.database_url.get_secret_value(),
        timeout_seconds=settings.db_connect_timeout_seconds,
    )
    assert result.status == "ok", result.detail
    assert result.metadata.get("pgvector_installed") is True


@pytest.mark.asyncio
async def test_live_redis_readiness() -> None:
    settings = Settings()
    result = await check_redis_readiness(
        settings.redis_url.get_secret_value(),
        timeout_seconds=settings.redis_connect_timeout_seconds,
    )
    assert result.status == "ok", result.detail
