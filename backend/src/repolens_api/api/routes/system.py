"""Non-sensitive runtime system metadata endpoint with schema and worker diagnostics."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.core.config import Settings, get_settings
from repolens_api.db.models import (
    ChunkEmbedding,
    CodeChunk,
    IndexingJob,
    Repository,
    Snapshot,
    WebhookDelivery,
)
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
    expected_revision: str = "0006_phase5_incremental_sync"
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
                expected_revision="0006_phase5_incremental_sync",
                migrated=(rev == "0006_phase5_incremental_sync"),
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
            "github_webhook_secret_configured": settings.has_github_webhook_secret(),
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
                name="Incremental Commit-Diff Indexing & Webhooks",
                target_phase="Phase 5",
                status="implemented",
                summary=(
                    "Git commit-diff incremental indexing with embedding reuse, "
                    "signature-verified GitHub webhooks with coalescing, and snapshot retention."
                ),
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


class OperationalMetricsResponse(BaseModel):
    """Real-time PostgreSQL and Redis operational counters (never fabricated)."""

    repositories: int = 0
    snapshots: int = 0
    snapshots_by_mode: dict[str, int] = {}
    chunks: int = 0
    embeddings: int = 0
    jobs_by_status: dict[str, int] = {}
    webhook_deliveries_by_status: dict[str, int] = {}
    active_workers: int = 0


@router.get(
    "/metrics",
    response_model=OperationalMetricsResponse,
    summary="Operational database and worker counters for observability",
)
async def get_system_metrics(
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> OperationalMetricsResponse:
    """Query authoritative counts from PostgreSQL and active worker heartbeats from Redis."""

    def _collect(session: Session) -> OperationalMetricsResponse:
        repo_cnt = int(session.scalar(select(func.count(Repository.id))) or 0)
        snap_cnt = int(session.scalar(select(func.count(Snapshot.id))) or 0)
        chunk_cnt = int(session.scalar(select(func.count(CodeChunk.id))) or 0)
        emb_cnt = int(session.scalar(select(func.count(ChunkEmbedding.id))) or 0)
        snap_modes = {
            str(r[0]): int(r[1])
            for r in session.execute(
                select(Snapshot.indexing_mode, func.count(Snapshot.id)).group_by(
                    Snapshot.indexing_mode
                )
            ).all()
        }
        job_statuses = {
            str(r[0]): int(r[1])
            for r in session.execute(
                select(IndexingJob.status, func.count(IndexingJob.id)).group_by(IndexingJob.status)
            ).all()
        }
        wh_statuses = {
            str(r[0]): int(r[1])
            for r in session.execute(
                select(WebhookDelivery.status, func.count(WebhookDelivery.id)).group_by(
                    WebhookDelivery.status
                )
            ).all()
        }
        return OperationalMetricsResponse(
            repositories=repo_cnt,
            snapshots=snap_cnt,
            snapshots_by_mode=snap_modes,
            chunks=chunk_cnt,
            embeddings=emb_cnt,
            jobs_by_status=job_statuses,
            webhook_deliveries_by_status=wh_statuses,
        )

    metrics = await db.run_in_session(_collect)
    try:
        workers = await asyncio.wait_for(
            queue.list_active_workers(),
            timeout=settings.redis_connect_timeout_seconds,
        )
        metrics.active_workers = len(workers)
    except (RedisError, TimeoutError, OSError):
        pass
    return metrics
