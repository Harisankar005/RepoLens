"""Non-sensitive runtime system metadata endpoint with schema and worker diagnostics."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.core.config import Settings, get_settings
from repolens_api.db.session import Database
from repolens_api.worker.queue import RedisJobQueue

router = APIRouter(prefix="/api/v1/system", tags=["system"])


class PhaseCapability(BaseModel):
    """Status of a subsystem relative to the phased roadmap."""

    id: str
    name: str
    target_phase: str
    status: Literal["implemented", "planned"]
    summary: str


class SchemaDiagnostics(BaseModel):
    """PostgreSQL Alembic schema diagnostic summary."""

    alembic_revision: str | None = None
    expected_revision: str = "0004_phase4_dependency_graph"
    migrated: bool = False


class WorkerDiagnosticItem(BaseModel):
    """Live worker process telemetry reported via Redis."""

    worker_id: str
    active_jobs: int
    concurrency: int
    updated_at: str


class WorkerDiagnostics(BaseModel):
    """Summary of active indexing worker processes."""

    active_workers: int = 0
    total_concurrency: int = 0
    workers: list[WorkerDiagnosticItem] = []


class SystemInfoResponse(BaseModel):
    """Redacted runtime configuration, phase status, and worker/schema diagnostics."""

    service: str
    version: str
    phase: str
    environment: str
    targets: dict[str, str]
    integrations: dict[str, bool]
    capabilities: list[PhaseCapability]
    schema_info: SchemaDiagnostics = SchemaDiagnostics()
    worker_info: WorkerDiagnostics = WorkerDiagnostics()
    ai_config: dict[str, str | int] = {}


@router.get(
    "/info",
    response_model=SystemInfoResponse,
    summary="Runtime configuration, phase capabilities, and worker/schema diagnostics",
)
async def get_system_info(
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> SystemInfoResponse:
    """Return non-secret system metadata, live diagnostics, and accurate phase status."""
    schema_diag = SchemaDiagnostics()
    worker_diag = WorkerDiagnostics()

    # Best-effort bounded diagnostics so /api/v1/system/info stays resilient in offline tests.
    if getattr(request.app.state, "database", None) is not None or settings.env != "test":
        try:
            rev = await asyncio.wait_for(
                asyncio.to_thread(db.get_alembic_revision),
                timeout=settings.db_connect_timeout_seconds,
            )
            schema_diag = SchemaDiagnostics(
                alembic_revision=rev,
                expected_revision="0004_phase4_dependency_graph",
                migrated=(rev == "0004_phase4_dependency_graph"),
            )
        except (SQLAlchemyError, TimeoutError, OSError):
            pass

    if getattr(request.app.state, "job_queue", None) is not None or settings.env != "test":
        try:
            workers = await asyncio.wait_for(
                queue.list_active_workers(),
                timeout=settings.redis_connect_timeout_seconds,
            )
            worker_diag = WorkerDiagnostics(
                active_workers=len(workers),
                total_concurrency=sum(w.concurrency for w in workers),
                workers=[
                    WorkerDiagnosticItem(
                        worker_id=w.worker_id,
                        active_jobs=w.active_jobs,
                        concurrency=w.concurrency,
                        updated_at=w.updated_at,
                    )
                    for w in workers
                ],
            )
        except (RedisError, TimeoutError, OSError):
            pass

    return SystemInfoResponse(
        service=settings.app_name,
        version=settings.version,
        phase=settings.phase,
        environment=settings.env,
        targets={
            "postgres": settings.database_target_label(),
            "redis": settings.redis_target_label(),
        },
        integrations={
            "gemini_api_key_configured": settings.has_gemini_key(),
            "github_token_configured": settings.has_github_token(),
        },
        capabilities=[
            PhaseCapability(
                id="foundation-api",
                name="Control Plane, Liveness & Readiness Probes",
                target_phase="Phase 1",
                status="implemented",
                summary=(
                    "FastAPI service with structured JSON logging, secret-safe config, "
                    "and real Postgres/pgvector + Redis probes."
                ),
            ),
            PhaseCapability(
                id="ast-indexing",
                name="GitHub Ingestion & Tree-sitter AST Indexing",
                target_phase="Phase 2",
                status="implemented",
                summary=(
                    "Secure shallow Git cloning, Python/JS/TS/TSX/Go AST parsing, "
                    "deterministic structural chunking, and Redis-backed async worker."
                ),
            ),
            PhaseCapability(
                id="hybrid-rag",
                name="Hybrid Retrieval & Citation-Backed RAG",
                target_phase="Phase 3",
                status="implemented",
                summary=(
                    "pgvector HNSW + PostgreSQL lexical search fused with RRF "
                    "and Gemini citation synthesis with SSE streaming."
                ),
            ),
            PhaseCapability(
                id="dependency-graph",
                name="Dependency Graph Extraction & Explorer",
                target_phase="Phase 4",
                status="implemented",
                summary=(
                    "Tree-sitter import, call, inheritance, and interface graphs with "
                    "Tarjan SCC cycles, blast-radius impact analysis, and interactive UI."
                ),
            ),
            PhaseCapability(
                id="incremental-sync",
                name="Incremental Commit-Diff Indexing",
                target_phase="Phase 5",
                status="planned",
                summary="Delta re-indexing on git diffs and webhook triggers.",
            ),
        ],
        schema_info=schema_diag,
        worker_info=worker_diag,
        ai_config={
            "embedding_provider": settings.embedding_provider,
            "embedding_model": settings.embedding_model,
            "embedding_dimensions": settings.embedding_dimensions,
            "embedding_config_version": settings.embedding_config_version,
            "generation_model": settings.gemini_generation_model,
            "rrf_k": settings.rag_rrf_k,
        },
    )
