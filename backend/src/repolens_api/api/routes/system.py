"""Non-sensitive runtime system metadata endpoint."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from repolens_api.core.config import Settings, get_settings

router = APIRouter(prefix="/api/v1/system", tags=["system"])


class PhaseCapability(BaseModel):
    """Status of a subsystem relative to the phased roadmap."""

    id: str
    name: str
    target_phase: str
    status: Literal["implemented", "planned"]
    summary: str


class SystemInfoResponse(BaseModel):
    """Redacted runtime configuration and phase status."""

    service: str
    version: str
    phase: str
    environment: str
    targets: dict[str, str]
    integrations: dict[str, bool]
    capabilities: list[PhaseCapability]


@router.get(
    "/info",
    response_model=SystemInfoResponse,
    summary="Runtime configuration and phase capability summary",
)
async def get_system_info(settings: Settings = Depends(get_settings)) -> SystemInfoResponse:
    """Return non-secret system metadata and accurate phase implementation status."""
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
                status="planned",
                summary=(
                    "Repository cloning, AST-aware structural chunking, "
                    "and Redis-backed async indexing jobs."
                ),
            ),
            PhaseCapability(
                id="hybrid-rag",
                name="Hybrid Retrieval & Citation-Backed RAG",
                target_phase="Phase 3",
                status="planned",
                summary=(
                    "pgvector HNSW + PostgreSQL lexical search fused with RRF "
                    "and Gemini citation synthesis."
                ),
            ),
            PhaseCapability(
                id="dependency-graph",
                name="Dependency Graph Extraction & Explorer",
                target_phase="Phase 4",
                status="planned",
                summary="Static import and symbol-reference graphs rendered interactively.",
            ),
            PhaseCapability(
                id="incremental-sync",
                name="Incremental Commit-Diff Indexing",
                target_phase="Phase 5",
                status="planned",
                summary="Delta re-indexing on git diffs and webhook triggers.",
            ),
        ],
    )
