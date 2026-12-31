"""Live integration tests against PostgreSQL (pgvector) and Redis.

Skipped unless RUN_INTEGRATION_TESTS=1 is set in the environment.
"""

from __future__ import annotations

import os
import uuid

import pytest

from repolens_api.core.config import Settings
from repolens_api.infrastructure.postgres import check_postgres_readiness
from repolens_api.infrastructure.redis import check_redis_readiness
from repolens_api.worker import queue as queue_module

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


@pytest.mark.asyncio
async def test_ack_removes_only_processed_stream_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"repolens:test:ack:{uuid.uuid4()}"
    group = "test-workers"
    monkeypatch.setattr(queue_module, "STREAM_KEY", key)
    monkeypatch.setattr(queue_module, "CONSUMER_GROUP", group)
    queue = queue_module.RedisJobQueue(Settings().redis_url.get_secret_value())
    client = queue._client
    try:
        await client.xgroup_create(key, group, id="0", mkstream=True)
        ids = [await client.xadd(key, {"job_id": str(uuid.uuid4())}) for _ in range(3)]
        await client.xreadgroup(group, "first", {key: ">"}, count=2)
        await queue.ack_job(ids[0])
        await queue.ack_job(ids[2])  # Unread, therefore must not be deleted.
        assert [entry[0] for entry in await client.xrange(key)] == ids[1:]
        recovered = await queue.claim_pending_jobs(consumer_name="second", min_idle_ms=0)
        assert [msg.message_id for msg in recovered] == [ids[1]]
        await queue.ack_job(ids[1])
        assert [entry[0] for entry in await client.xrange(key)] == [ids[2]]
    finally:
        await client.delete(key)
        await queue.aclose()
