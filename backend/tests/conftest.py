"""Shared pytest fixtures for RepoLens backend tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from repolens_api.core.config import Settings
from repolens_api.main import create_app


@pytest.fixture
def test_settings() -> Settings:
    """Provide deterministic test settings without reading host .env files."""
    return Settings(
        _env_file=None,
        env="test",
        log_level="WARNING",
        log_format="json",
        database_url=SecretStr("postgresql://repolens:super_secret_pw@db.internal:5432/repolens"),
        redis_url=SecretStr("redis://redis.internal:6379/1"),
        gemini_api_key=SecretStr("fake-gemini-key-for-redaction-test"),
        github_token=None,
    )


@pytest.fixture
def app(test_settings: Settings) -> FastAPI:
    """Create a FastAPI app bound to test settings."""
    return create_app(settings=test_settings)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Provide an async HTTP client targeting the in-process FastAPI app."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
