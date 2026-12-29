"""PostgreSQL and pgvector readiness probe."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class DependencyCheckResult(BaseModel):
    """Structured health/readiness check outcome for an infrastructure dependency."""

    name: str
    status: Literal["ok", "error"]
    latency_ms: float = Field(ge=0.0)
    detail: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


def _probe_sync(database_url: str, connect_timeout: int) -> tuple[str | None, bool]:
    """Run synchronous psycopg readiness queries when ProactorEventLoop is active on Windows."""
    with (
        psycopg.connect(database_url, connect_timeout=connect_timeout) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT 1;")
        cur.fetchone()
        cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector';")
        row = cur.fetchone()
        pgvector_version = str(row[0]) if row and row[0] else None

        cur.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm');")
        trgm_row = cur.fetchone()
        pg_trgm_enabled = bool(trgm_row and trgm_row[0])
        return pgvector_version, pg_trgm_enabled


async def check_postgres_readiness(
    database_url: str,
    timeout_seconds: float = 2.0,
) -> DependencyCheckResult:
    """Verify PostgreSQL connectivity and that the pgvector extension is installed."""
    started = time.perf_counter()
    connect_timeout = max(1, int(timeout_seconds))

    async def _probe_async() -> tuple[str | None, bool]:
        async with (
            await psycopg.AsyncConnection.connect(
                database_url,
                connect_timeout=connect_timeout,
            ) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT 1;")
            await cur.fetchone()
            await cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector';")
            row = await cur.fetchone()
            pgvector_version = str(row[0]) if row and row[0] else None

            await cur.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm');"
            )
            trgm_row = await cur.fetchone()
            pg_trgm_enabled = bool(trgm_row and trgm_row[0])
            return pgvector_version, pg_trgm_enabled

    async def _probe() -> tuple[str | None, bool]:
        try:
            return await _probe_async()
        except psycopg.InterfaceError as exc:
            if "ProactorEventLoop" not in str(exc):
                raise
            return await asyncio.to_thread(_probe_sync, database_url, connect_timeout)

    try:
        pgvector_version, pg_trgm_enabled = await asyncio.wait_for(
            _probe(),
            timeout=timeout_seconds,
        )
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if pgvector_version is None:
            return DependencyCheckResult(
                name="postgres",
                status="error",
                latency_ms=latency_ms,
                detail=(
                    "PostgreSQL connected, but required extension 'vector' (pgvector) is missing."
                ),
                metadata={"pgvector_installed": False, "pg_trgm_installed": pg_trgm_enabled},
            )

        return DependencyCheckResult(
            name="postgres",
            status="ok",
            latency_ms=latency_ms,
            detail="Connected and pgvector extension verified.",
            metadata={
                "pgvector_installed": True,
                "pgvector_version": pgvector_version,
                "pg_trgm_installed": pg_trgm_enabled,
            },
        )
    except TimeoutError:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        logger.warning("PostgreSQL readiness probe timed out", extra={"latency_ms": latency_ms})
        return DependencyCheckResult(
            name="postgres",
            status="error",
            latency_ms=latency_ms,
            detail=f"PostgreSQL readiness check timed out after {timeout_seconds:.1f}s.",
        )
    except (psycopg.Error, OSError) as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        logger.warning(
            "PostgreSQL readiness probe failed",
            extra={"error_type": type(exc).__name__, "latency_ms": latency_ms},
        )
        return DependencyCheckResult(
            name="postgres",
            status="error",
            latency_ms=latency_ms,
            detail=f"PostgreSQL connection failed ({type(exc).__name__}).",
        )
