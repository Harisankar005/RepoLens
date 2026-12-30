"""Unit tests for /health, /ready, /api/v1/system/info, and request headers."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from repolens_api.api.routes import health as health_routes
from repolens_api.infrastructure.postgres import DependencyCheckResult


@pytest.mark.asyncio
async def test_health_endpoint_returns_ok_and_request_id(client: AsyncClient) -> None:
    response = await client.get("/health", headers={"X-Request-ID": "req-123"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-123"

    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "RepoLens"
    assert body["version"] == "1.0.0"
    assert body["phase"] == "phase-5-incremental-indexing"
    assert "timestamp" in body


@pytest.mark.asyncio
async def test_ready_returns_200_when_all_dependencies_healthy(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_routes,
        "check_postgres_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="postgres",
                status="ok",
                latency_ms=3.2,
                detail="Connected and pgvector extension verified.",
                metadata={"pgvector_installed": True, "pgvector_version": "0.8.0"},
            )
        ),
    )
    monkeypatch.setattr(
        health_routes,
        "check_redis_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="redis",
                status="ok",
                latency_ms=1.1,
                detail="Connected and PING succeeded.",
            )
        ),
    )

    response = await client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["postgres"]["status"] == "ok"
    assert body["checks"]["postgres"]["metadata"]["pgvector_version"] == "0.8.0"
    assert body["checks"]["redis"]["status"] == "ok"


@pytest.mark.asyncio
async def test_ready_returns_503_when_postgres_fails(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_routes,
        "check_postgres_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="postgres",
                status="error",
                latency_ms=15.0,
                detail="PostgreSQL connection failed (OperationalError).",
            )
        ),
    )
    monkeypatch.setattr(
        health_routes,
        "check_redis_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="redis",
                status="ok",
                latency_ms=1.0,
                detail="Connected and PING succeeded.",
            )
        ),
    )

    response = await client.get("/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["postgres"]["status"] == "error"
    assert body["checks"]["redis"]["status"] == "ok"


@pytest.mark.asyncio
async def test_ready_returns_503_when_redis_fails(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_routes,
        "check_postgres_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="postgres",
                status="ok",
                latency_ms=2.5,
                detail="Connected and pgvector extension verified.",
            )
        ),
    )
    monkeypatch.setattr(
        health_routes,
        "check_redis_readiness",
        AsyncMock(
            return_value=DependencyCheckResult(
                name="redis",
                status="error",
                latency_ms=2000.0,
                detail="Redis readiness check timed out after 2.0s.",
            )
        ),
    )

    response = await client.get("/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["redis"]["status"] == "error"


@pytest.mark.asyncio
async def test_system_info_never_leaks_secrets_and_reports_phase_boundaries(
    client: AsyncClient,
) -> None:
    response = await client.get("/api/v1/system/info")
    assert response.status_code == 200
    raw = json.dumps(response.json())

    assert "super_secret_pw" not in raw
    assert "fake-gemini-key-for-redaction-test" not in raw

    body = response.json()
    assert body["targets"]["postgres"] == "db.internal:5432/repolens"
    assert body["targets"]["redis"] == "redis.internal:6379/1"
    assert body["integrations"]["gemini_api_key_configured"] is True
    assert body["integrations"]["github_token_configured"] is False

    by_id = {cap["id"]: cap for cap in body["capabilities"]}
    assert by_id["foundation-api"]["status"] == "implemented"
    assert by_id["ast-indexing"]["status"] == "implemented"
    assert by_id["hybrid-rag"]["status"] == "implemented"
    assert "schema_info" in body
    assert "worker_info" in body
    assert "ai_config" in body
