"""Unit tests for PostgreSQL and Redis readiness probes."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
import redis.asyncio as redis_async
from redis.exceptions import ConnectionError as RedisConnectionError

from repolens_api.infrastructure import postgres as pg_probe
from repolens_api.infrastructure import redis as redis_probe


class _FakeCursor:
    def __init__(self, pgvector_version: str | None, pg_trgm_enabled: bool) -> None:
        self._pgvector_version = pgvector_version
        self._pg_trgm_enabled = pg_trgm_enabled
        self._last_query = ""

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, query: str) -> None:
        self._last_query = query

    async def fetchone(self) -> tuple[object, ...] | None:
        if "SELECT 1" in self._last_query:
            return (1,)
        if "extname = 'vector'" in self._last_query:
            return (self._pgvector_version,) if self._pgvector_version else None
        if "extname = 'pg_trgm'" in self._last_query:
            return (self._pg_trgm_enabled,)
        return None


class _FakeConnection:
    def __init__(self, pgvector_version: str | None, pg_trgm_enabled: bool) -> None:
        self._pgvector_version = pgvector_version
        self._pg_trgm_enabled = pg_trgm_enabled

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._pgvector_version, self._pg_trgm_enabled)


@pytest.mark.asyncio
async def test_postgres_probe_succeeds_with_pgvector(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_connect(_dsn: str, **_kwargs: object) -> _FakeConnection:
        return _FakeConnection(pgvector_version="0.8.0", pg_trgm_enabled=True)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_connect)

    result = await pg_probe.check_postgres_readiness("postgresql://u:secret@localhost:5432/db")
    assert result.status == "ok"
    assert result.metadata["pgvector_installed"] is True
    assert result.metadata["pgvector_version"] == "0.8.0"
    assert result.metadata["pg_trgm_installed"] is True


@pytest.mark.asyncio
async def test_postgres_probe_fails_closed_if_pgvector_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_connect(_dsn: str, **_kwargs: object) -> _FakeConnection:
        return _FakeConnection(pgvector_version=None, pg_trgm_enabled=False)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_connect)

    result = await pg_probe.check_postgres_readiness("postgresql://u:secret@localhost:5432/db")
    assert result.status == "error"
    assert result.detail is not None
    assert "pgvector" in result.detail
    assert result.metadata["pgvector_installed"] is False


@pytest.mark.asyncio
async def test_postgres_probe_sanitizes_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_connect(_dsn: str, **_kwargs: object) -> _FakeConnection:
        raise psycopg.OperationalError("connection failed for password=secret_pw")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_connect)

    result = await pg_probe.check_postgres_readiness("postgresql://u:secret_pw@localhost:5432/db")
    assert result.status == "error"
    assert result.detail == "PostgreSQL connection failed (OperationalError)."
    assert "secret_pw" not in result.detail


@pytest.mark.asyncio
async def test_postgres_probe_falls_back_on_proactor_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_async_connect(_dsn: str, **_kwargs: object) -> _FakeConnection:
        raise psycopg.InterfaceError("Psycopg cannot use the 'ProactorEventLoop' to run in async")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_async_connect)
    monkeypatch.setattr(pg_probe, "_probe_sync", lambda _dsn, _timeout: ("0.8.0", True))

    result = await pg_probe.check_postgres_readiness("postgresql://u:secret@localhost:5432/db")
    assert result.status == "ok"
    assert result.metadata["pgvector_version"] == "0.8.0"
    assert result.metadata["pg_trgm_installed"] is True


@pytest.mark.asyncio
async def test_redis_probe_succeeds_and_closes_client(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = MagicMock()
    fake_client.ping = AsyncMock(return_value=True)
    fake_client.aclose = AsyncMock(return_value=None)

    monkeypatch.setattr(redis_async.Redis, "from_url", lambda *_a, **_kw: fake_client)

    result = await redis_probe.check_redis_readiness("redis://localhost:6379/0")
    assert result.status == "ok"
    fake_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_redis_probe_handles_connection_error_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = MagicMock()
    fake_client.ping = AsyncMock(side_effect=RedisConnectionError("refused"))
    fake_client.aclose = AsyncMock(return_value=None)

    monkeypatch.setattr(redis_async.Redis, "from_url", lambda *_a, **_kw: fake_client)

    result = await redis_probe.check_redis_readiness("redis://localhost:6379/0")
    assert result.status == "error"
    assert result.detail == "Redis connection failed (ConnectionError)."
    fake_client.aclose.assert_awaited_once()
