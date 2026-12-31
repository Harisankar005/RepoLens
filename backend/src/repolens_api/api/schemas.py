"""Typed Pydantic v2 request and response schemas for Phase 2 REST endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from repolens_api.db.base import utcnow
from repolens_api.db.models import (
    EmbeddingJob,
    IndexedFile,
    IndexingJob,
    Repository,
    Snapshot,
    Symbol,
    WebhookDelivery,
)
from repolens_api.db.repository_store import LanguageStat
from repolens_api.graph.models import GraphEdgeView, GraphNodeView
from repolens_api.rag.citations import VerifiedCitation
from repolens_api.rag.generator import GenerationUsage
from repolens_api.retrieval.fusion import build_github_permalink
from repolens_api.retrieval.models import RetrievalMode, RetrievedChunk, VectorSearchMode


class CreateRepositoryRequest(BaseModel):
    """Request body for submitting a public GitHub repository for indexing."""

    url: str = Field(..., min_length=1, max_length=512)
    branch_or_ref: str | None = Field(default=None, max_length=255)


class ReindexRepositoryRequest(BaseModel):
    """Optional request body for triggering an incremental or full re-index."""

    branch_or_ref: str | None = Field(default=None, max_length=255)
    mode: Literal["auto", "full"] = "auto"


class SnapshotSummary(BaseModel):
    """Immutable commit-pinned snapshot summary."""

    id: uuid.UUID
    repository_id: uuid.UUID
    parent_snapshot_id: uuid.UUID | None = None
    commit_sha: str
    branch_or_ref: str
    status: str
    indexing_mode: str = "full"
    fallback_reason: str | None = None
    diff_summary_json: dict[str, Any] = Field(default_factory=dict)
    parser_config_version: str
    chunk_config: dict[str, Any]
    file_count: int
    skipped_file_count: int
    failed_file_count: int
    chunk_count: int
    symbol_count: int
    graph_node_count: int = 0
    graph_edge_count: int = 0
    total_source_bytes: int
    clone_duration_ms: float | None
    parse_duration_ms: float | None
    graph_recompute_duration_ms: float | None = None
    persist_duration_ms: float | None
    retention_protected: bool = False
    started_at: datetime
    completed_at: datetime | None
    created_at: datetime

    @classmethod
    def from_orm_model(
        cls,
        snap: Snapshot,
        *,
        retention_protected: bool = False,
    ) -> SnapshotSummary:
        return cls(
            id=snap.id,
            repository_id=snap.repository_id,
            parent_snapshot_id=getattr(snap, "parent_snapshot_id", None),
            commit_sha=snap.commit_sha,
            branch_or_ref=snap.branch_or_ref,
            status=snap.status,
            indexing_mode=getattr(snap, "indexing_mode", "full") or "full",
            fallback_reason=getattr(snap, "fallback_reason", None),
            diff_summary_json=dict(getattr(snap, "diff_summary_json", {}) or {}),
            parser_config_version=snap.parser_config_version,
            chunk_config=dict(snap.chunk_config),
            file_count=snap.file_count,
            skipped_file_count=snap.skipped_file_count,
            failed_file_count=snap.failed_file_count,
            chunk_count=snap.chunk_count,
            symbol_count=snap.symbol_count,
            graph_node_count=int(getattr(snap, "graph_node_count", 0) or 0),
            graph_edge_count=int(getattr(snap, "graph_edge_count", 0) or 0),
            total_source_bytes=snap.total_source_bytes,
            clone_duration_ms=snap.clone_duration_ms,
            parse_duration_ms=snap.parse_duration_ms,
            graph_recompute_duration_ms=getattr(snap, "graph_recompute_duration_ms", None),
            persist_duration_ms=snap.persist_duration_ms,
            retention_protected=retention_protected,
            started_at=snap.started_at,
            completed_at=snap.completed_at,
            created_at=snap.created_at,
        )


class JobSummary(BaseModel):
    """Indexing job lifecycle status and live pipeline progress."""

    id: uuid.UUID
    repository_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    base_snapshot_id: uuid.UUID | None = None
    requested_ref: str | None
    resolved_commit_sha: str | None
    base_commit_sha: str | None = None
    target_commit_sha: str | None = None
    indexing_mode: str = "auto"
    trigger_source: str = "manual"
    status: str
    current_stage: str
    attempt_count: int
    max_attempts: int
    cancel_requested: bool
    discovered_files: int
    processed_files: int
    produced_chunks: int
    extracted_symbols: int
    reused_files: int = 0
    reparsed_files: int = 0
    reused_chunks: int = 0
    recomputed_chunks: int = 0
    reused_embeddings: int = 0
    fallback_reason: str | None = None
    coalesced_count: int = 0
    elapsed_seconds: float
    error_code: str | None
    error_message: str | None
    retryable: bool
    worker_id: str | None
    heartbeat_at: datetime | None
    next_retry_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, job: IndexingJob) -> JobSummary:
        ref_start = job.started_at or job.created_at
        ref_end = job.completed_at or utcnow()
        elapsed = max(0.0, round((ref_end - ref_start).total_seconds(), 2))
        return cls(
            id=job.id,
            repository_id=job.repository_id,
            snapshot_id=job.snapshot_id,
            base_snapshot_id=getattr(job, "base_snapshot_id", None),
            requested_ref=job.requested_ref,
            resolved_commit_sha=job.resolved_commit_sha,
            base_commit_sha=getattr(job, "base_commit_sha", None),
            target_commit_sha=getattr(job, "target_commit_sha", None),
            indexing_mode=getattr(job, "indexing_mode", "auto") or "auto",
            trigger_source=getattr(job, "trigger_source", "manual") or "manual",
            status=job.status,
            current_stage=job.current_stage,
            attempt_count=job.attempt_count,
            max_attempts=job.max_attempts,
            cancel_requested=job.cancel_requested,
            discovered_files=job.discovered_files,
            processed_files=job.processed_files,
            produced_chunks=job.produced_chunks,
            extracted_symbols=job.extracted_symbols,
            reused_files=int(getattr(job, "reused_files", 0) or 0),
            reparsed_files=int(getattr(job, "reparsed_files", 0) or 0),
            reused_chunks=int(getattr(job, "reused_chunks", 0) or 0),
            recomputed_chunks=int(getattr(job, "recomputed_chunks", 0) or 0),
            reused_embeddings=int(getattr(job, "reused_embeddings", 0) or 0),
            fallback_reason=getattr(job, "fallback_reason", None),
            coalesced_count=int(getattr(job, "coalesced_count", 0) or 0),
            elapsed_seconds=elapsed,
            error_code=job.error_code,
            error_message=job.error_message,
            retryable=job.retryable,
            worker_id=job.worker_id,
            heartbeat_at=job.heartbeat_at,
            next_retry_at=job.next_retry_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            created_at=job.created_at,
            updated_at=job.updated_at,
        )


class RepositorySummary(BaseModel):
    """Repository overview with latest completed snapshot and latest job."""

    id: uuid.UUID
    canonical_url: str
    owner: str
    name: str
    default_branch: str | None
    latest_snapshot_id: uuid.UUID | None
    latest_snapshot: SnapshotSummary | None
    latest_job: JobSummary | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(
        cls,
        repo: Repository,
        *,
        latest_job: IndexingJob | None = None,
    ) -> RepositorySummary:
        snap_summary = (
            SnapshotSummary.from_orm_model(repo.latest_snapshot)
            if repo.latest_snapshot is not None
            else None
        )
        job_summary = JobSummary.from_orm_model(latest_job) if latest_job is not None else None
        return cls(
            id=repo.id,
            canonical_url=repo.canonical_url,
            owner=repo.owner,
            name=repo.name,
            default_branch=repo.default_branch,
            latest_snapshot_id=repo.latest_snapshot_id,
            latest_snapshot=snap_summary,
            latest_job=job_summary,
            created_at=repo.created_at,
            updated_at=repo.updated_at,
        )


class LanguageStatResponse(BaseModel):
    """Aggregated language statistics derived from indexed files."""

    language: str
    file_count: int
    line_count: int
    total_bytes: int

    @classmethod
    def from_stat(cls, stat: LanguageStat) -> LanguageStatResponse:
        return cls(
            language=stat.language,
            file_count=stat.file_count,
            line_count=stat.line_count,
            total_bytes=stat.total_bytes,
        )


class RepositorySubmissionResponse(BaseModel):
    """HTTP 202 response returned after submitting or re-indexing a repository."""

    repository: RepositorySummary
    job: JobSummary
    queue_dispatched: bool


class RepositoryDetailResponse(BaseModel):
    """Detailed repository view including language distribution."""

    repository: RepositorySummary
    language_distribution: list[LanguageStatResponse]


class PaginatedRepositoriesResponse(BaseModel):
    """Paginated list of registered repositories."""

    items: list[RepositorySummary]
    total: int
    limit: int
    offset: int


class IndexedFileItem(BaseModel):
    """Indexed file metadata within a snapshot."""

    id: uuid.UUID
    snapshot_id: uuid.UUID
    path: str
    language: str
    size_bytes: int
    content_sha256: str
    line_count: int
    parse_status: str
    parse_error: str | None
    created_at: datetime

    @classmethod
    def from_orm_model(cls, f: IndexedFile) -> IndexedFileItem:
        return cls(
            id=f.id,
            snapshot_id=f.snapshot_id,
            path=f.path,
            language=f.language,
            size_bytes=f.size_bytes,
            content_sha256=f.content_sha256,
            line_count=f.line_count,
            parse_status=f.parse_status,
            parse_error=f.parse_error,
            created_at=f.created_at,
        )


class PaginatedFilesResponse(BaseModel):
    """Paginated list of indexed files for a repository snapshot."""

    snapshot_id: uuid.UUID | None
    items: list[IndexedFileItem]
    total: int
    limit: int
    offset: int


class SymbolItem(BaseModel):
    """Extracted symbol declaration with source provenance."""

    id: uuid.UUID
    snapshot_id: uuid.UUID
    file_id: uuid.UUID
    file_path: str
    language: str
    name: str
    qualified_name: str
    symbol_type: str
    scope: str | None
    signature: str | None
    docstring: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    metadata: dict[str, Any]
    created_at: datetime

    @classmethod
    def from_row(cls, sym: Symbol, file_path: str, language: str) -> SymbolItem:
        return cls(
            id=sym.id,
            snapshot_id=sym.snapshot_id,
            file_id=sym.file_id,
            file_path=file_path,
            language=language,
            name=sym.name,
            qualified_name=sym.qualified_name,
            symbol_type=sym.symbol_type,
            scope=sym.scope,
            signature=sym.signature,
            docstring=sym.docstring,
            start_line=sym.start_line,
            end_line=sym.end_line,
            start_byte=sym.start_byte,
            end_byte=sym.end_byte,
            metadata=dict(sym.metadata_json),
            created_at=sym.created_at,
        )


class PaginatedSymbolsResponse(BaseModel):
    """Paginated list of extracted symbols for a repository snapshot."""

    snapshot_id: uuid.UUID | None
    items: list[SymbolItem]
    total: int
    limit: int
    offset: int


class EmbedRepositoryRequest(BaseModel):
    """Optional request body for triggering snapshot embedding generation."""

    snapshot_id: uuid.UUID | None = None


class EmbeddingJobSummary(BaseModel):
    """Authoritative embedding job status, progress, and deduplication telemetry."""

    id: uuid.UUID
    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    model_name: str
    dimensions: int
    config_version: str
    status: str
    current_stage: str
    attempt_count: int
    max_attempts: int
    cancel_requested: bool
    total_chunks: int
    eligible_chunks: int
    embedded_chunks: int
    unique_inputs: int
    cache_hits: int
    provider_requests: int
    total_tokens: int
    estimated_cost_usd: float
    elapsed_seconds: float
    error_code: str | None
    error_message: str | None
    retryable: bool
    worker_id: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_model(cls, job: EmbeddingJob) -> EmbeddingJobSummary:
        ref_start = job.started_at or job.created_at
        ref_end = job.completed_at or utcnow()
        elapsed = max(0.0, round((ref_end - ref_start).total_seconds(), 2))
        return cls(
            id=job.id,
            repository_id=job.repository_id,
            snapshot_id=job.snapshot_id,
            model_name=job.model_name,
            dimensions=job.dimensions,
            config_version=job.config_version,
            status=job.status,
            current_stage=job.current_stage,
            attempt_count=job.attempt_count,
            max_attempts=job.max_attempts,
            cancel_requested=job.cancel_requested,
            total_chunks=job.total_chunks,
            eligible_chunks=job.eligible_chunks,
            embedded_chunks=job.embedded_chunks,
            unique_inputs=job.unique_inputs,
            cache_hits=job.cache_hits,
            provider_requests=job.provider_requests,
            total_tokens=job.total_tokens,
            estimated_cost_usd=job.estimated_cost_usd,
            elapsed_seconds=elapsed,
            error_code=job.error_code,
            error_message=job.error_message,
            retryable=job.retryable,
            worker_id=job.worker_id,
            started_at=job.started_at,
            completed_at=job.completed_at,
            created_at=job.created_at,
            updated_at=job.updated_at,
        )


class EmbeddingJobSubmissionResponse(BaseModel):
    """HTTP 202 response returned after queuing an embedding job."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    job: EmbeddingJobSummary
    queue_dispatched: bool


class EmbeddingStatusResponse(BaseModel):
    """Explicit separation of indexing readiness vs. model-compatible embedding readiness."""

    repository_id: uuid.UUID
    indexing_ready: bool
    latest_snapshot_id: uuid.UUID | None
    snapshot_id: uuid.UUID | None
    commit_sha: str | None
    embedding_ready: bool
    embedding_status: Literal["not_started", "in_progress", "ready", "partial", "failed"]
    provider_name: str
    model_name: str
    dimensions: int
    config_version: str
    total_chunks: int
    embedded_chunks: int
    last_error_code: str | None = None
    last_error_message: str | None = None
    ready_at: datetime | None = None
    latest_job: EmbeddingJobSummary | None = None


class SearchRequest(BaseModel):
    """Typed search request across dense, lexical, and RRF hybrid retrieval modes."""

    query: str = Field(..., min_length=1, max_length=1000)
    mode: RetrievalMode = "hybrid"
    top_k: int = Field(default=10, ge=1, le=50)
    vector_search_mode: VectorSearchMode = "hnsw"
    language: str | None = Field(default=None, max_length=64)
    path_prefix: str | None = Field(default=None, max_length=256)
    symbol_type: str | None = Field(default=None, max_length=64)
    snapshot_id: uuid.UUID | None = None


class SearchResultItem(BaseModel):
    """Single retrieved chunk with ranking telemetry and immutable GitHub permalink."""

    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    file_id: uuid.UUID
    file_path: str
    language: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    source_text: str
    char_count: int
    dense_rank: int | None = None
    dense_score: float | None = None
    lexical_rank: int | None = None
    lexical_score: float | None = None
    lexical_ts_score: float | None = None
    lexical_trgm_score: float | None = None
    lexical_exact_match: bool = False
    rrf_score: float | None = None
    fused_rank: int | None = None
    retrieval_sources: list[str] = []
    github_url: str

    @classmethod
    def from_retrieved(
        cls,
        chunk: RetrievedChunk,
        *,
        owner: str,
        name: str,
        commit_sha: str,
    ) -> SearchResultItem:
        return cls(
            chunk_id=chunk.chunk_id,
            snapshot_id=chunk.snapshot_id,
            file_id=chunk.file_id,
            file_path=chunk.file_path,
            language=chunk.language,
            chunk_type=chunk.chunk_type,
            qualified_name=chunk.qualified_name,
            start_line=chunk.start_line,
            end_line=chunk.end_line,
            source_text=chunk.source_text,
            char_count=chunk.char_count,
            dense_rank=chunk.dense_rank,
            dense_score=chunk.dense_score,
            lexical_rank=chunk.lexical_rank,
            lexical_score=chunk.lexical_score,
            lexical_ts_score=chunk.lexical_ts_score,
            lexical_trgm_score=chunk.lexical_trgm_score,
            lexical_exact_match=chunk.lexical_exact_match,
            rrf_score=chunk.rrf_score,
            fused_rank=chunk.fused_rank,
            retrieval_sources=list(chunk.retrieval_sources),
            github_url=build_github_permalink(
                owner=owner,
                name=name,
                commit_sha=commit_sha,
                file_path=chunk.file_path,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
            ),
        )


class SearchResponse(BaseModel):
    """Ranked search response with latency and candidate telemetry."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    mode: RetrievalMode
    vector_search_mode: VectorSearchMode
    rrf_k: int
    model_name: str | None
    dimensions: int | None
    config_version: str | None
    query_embedding_ms: float
    dense_db_ms: float
    lexical_db_ms: float
    fusion_ms: float
    total_ms: float
    dense_candidate_count: int
    lexical_candidate_count: int
    hnsw_fallback_used: bool
    items: list[SearchResultItem]


class AskRequest(BaseModel):
    """Typed Q&A request for grounded RAG generation."""

    question: str = Field(..., min_length=1, max_length=2000)
    mode: RetrievalMode = "hybrid"
    top_k: int = Field(default=8, ge=1, le=20)
    language: str | None = Field(default=None, max_length=64)
    path_prefix: str | None = Field(default=None, max_length=256)
    symbol_type: str | None = Field(default=None, max_length=64)
    snapshot_id: uuid.UUID | None = None


class CitationItem(BaseModel):
    """Server-verified source citation linked to an indexed snapshot span."""

    evidence_id: str
    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    file_path: str
    language: str
    qualified_name: str | None
    start_line: int
    end_line: int
    source_excerpt: str
    github_url: str

    @classmethod
    def from_verified(cls, cit: VerifiedCitation) -> CitationItem:
        return cls(
            evidence_id=cit.evidence_id,
            chunk_id=cit.chunk_id,
            snapshot_id=cit.snapshot_id,
            repository_id=cit.repository_id,
            commit_sha=cit.commit_sha,
            file_path=cit.file_path,
            language=cit.language,
            qualified_name=cit.qualified_name,
            start_line=cit.start_line,
            end_line=cit.end_line,
            source_excerpt=cit.source_excerpt,
            github_url=cit.github_url,
        )


class GenerationUsageItem(BaseModel):
    """Token consumption summary for an answer."""

    input_tokens: int
    output_tokens: int
    total_tokens: int
    reported_by_provider: bool

    @classmethod
    def from_usage(cls, usage: GenerationUsage) -> GenerationUsageItem:
        return cls(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            reported_by_provider=usage.reported_by_provider,
        )


class AskResponse(BaseModel):
    """Grounded answer response with verified citations and latency telemetry."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    question: str
    answer: str
    insufficient_evidence: bool
    grounding_status: Literal["verified", "repaired_verified", "insufficient_evidence"]
    repair_applied: bool
    citations: list[CitationItem]
    retrieved_chunks: list[SearchResultItem]
    model_name: str
    usage: GenerationUsageItem
    retrieval_ms: float
    generation_ms: float
    total_ms: float
    graph_context_edges_count: int = 0


class ChunkDetailResponse(BaseModel):
    """Verified indexed chunk excerpt with surrounding file context for citation inspection."""

    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    file_id: uuid.UUID
    file_path: str
    language: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    source_text: str
    context_before: str | None = None
    context_after: str | None = None
    context_start_line: int
    context_end_line: int
    context_before_end_line: int | None = None
    context_after_start_line: int | None = None
    github_url: str


# --- Phase 4: Dependency Graph & Code Intelligence Schemas ---


class GraphNodeItem(BaseModel):
    """Typed dependency graph node with degree, provenance, and cycle flag."""

    id: uuid.UUID
    node_key: str
    node_type: str
    label: str
    qualified_name: str | None
    language: str | None
    file_id: uuid.UUID | None
    symbol_id: uuid.UUID | None
    file_path: str | None
    start_line: int | None
    end_line: int | None
    is_external: bool
    is_unresolved: bool
    in_degree: int
    out_degree: int
    in_cycle: bool = False
    snapshot_in_cycle: bool = False
    scc_id: str | None = None
    depth: int = 0
    github_url: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_view(
        cls,
        node: GraphNodeView,
        *,
        owner: str,
        name: str,
        commit_sha: str,
    ) -> GraphNodeItem:
        github_url: str | None = None
        if node.file_path and not node.is_external and not node.is_unresolved:
            s_line = node.start_line or 1
            e_line = node.end_line or s_line
            github_url = build_github_permalink(
                owner=owner,
                name=name,
                commit_sha=commit_sha,
                file_path=node.file_path,
                start_line=s_line,
                end_line=e_line,
            )
        return cls(
            id=node.id,
            node_key=node.node_key,
            node_type=node.node_type,
            label=node.label,
            qualified_name=node.qualified_name,
            language=node.language,
            file_id=node.file_id,
            symbol_id=node.symbol_id,
            file_path=node.file_path,
            start_line=node.start_line,
            end_line=node.end_line,
            is_external=node.is_external,
            is_unresolved=node.is_unresolved,
            in_degree=node.in_degree,
            out_degree=node.out_degree,
            in_cycle=node.in_cycle,
            snapshot_in_cycle=node.snapshot_in_cycle,
            scc_id=node.scc_id,
            depth=node.depth,
            github_url=github_url,
            metadata_json=dict(node.metadata_json),
        )


class GraphEdgeItem(BaseModel):
    """Typed dependency edge with resolution confidence and source-line provenance."""

    id: uuid.UUID
    edge_uid: str
    source_node_id: uuid.UUID
    target_node_id: uuid.UUID
    source_label: str
    target_label: str
    source_file_path: str | None
    target_file_path: str | None
    source_symbol_id: uuid.UUID | None
    target_symbol_id: uuid.UUID | None
    edge_type: str
    target_kind: str
    resolution_status: str
    confidence: float
    target_identifier: str
    source_start_line: int | None
    source_end_line: int | None
    evidence_excerpt: str | None
    in_cycle: bool = False
    source_github_url: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_view(
        cls,
        edge: GraphEdgeView,
        *,
        owner: str,
        name: str,
        commit_sha: str,
    ) -> GraphEdgeItem:
        src_url: str | None = None
        if edge.source_file_path and edge.source_start_line:
            src_url = build_github_permalink(
                owner=owner,
                name=name,
                commit_sha=commit_sha,
                file_path=edge.source_file_path,
                start_line=edge.source_start_line,
                end_line=edge.source_end_line or edge.source_start_line,
            )
        return cls(
            id=edge.id,
            edge_uid=edge.edge_uid,
            source_node_id=edge.source_node_id,
            target_node_id=edge.target_node_id,
            source_label=edge.source_label,
            target_label=edge.target_label,
            source_file_path=edge.source_file_path,
            target_file_path=edge.target_file_path,
            source_symbol_id=edge.source_symbol_id,
            target_symbol_id=edge.target_symbol_id,
            edge_type=edge.edge_type,
            target_kind=edge.target_kind,
            resolution_status=edge.resolution_status,
            confidence=edge.confidence,
            target_identifier=edge.target_identifier,
            source_start_line=edge.source_start_line,
            source_end_line=edge.source_end_line,
            evidence_excerpt=edge.evidence_excerpt,
            in_cycle=edge.in_cycle,
            source_github_url=src_url,
            metadata_json=dict(edge.metadata_json),
        )


class GraphSummaryResponse(BaseModel):
    """Snapshot-scoped dependency graph metrics, hubs, and cycle counts."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    total_nodes: int
    total_edges: int
    node_counts_by_type: dict[str, int]
    edge_counts_by_type: dict[str, int]
    edge_counts_by_target_kind: dict[str, int]
    resolution_counts: dict[str, int]
    cycle_count: int | None
    cyclic_node_count: int | None
    file_cycle_count: int | None = 0
    symbol_cycle_count: int | None = 0
    cycle_summary_precomputed: bool = False
    cycle_summary_truncated: bool = False
    cycle_summary_truncation_reason: str | None = None
    top_depended_files: list[GraphNodeItem]
    top_depended_symbols: list[GraphNodeItem]
    languages: dict[str, int]


class PaginatedGraphNodesResponse(BaseModel):
    """Paginated graph node search result."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    items: list[GraphNodeItem]
    total: int
    limit: int
    offset: int


class GraphNeighborhoodResponse(BaseModel):
    """Bounded BFS neighborhood subgraph around a focus node."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    root_node: GraphNodeItem | None
    nodes: list[GraphNodeItem]
    edges: list[GraphEdgeItem]
    depth: int
    direction: Literal["both", "outgoing", "incoming"]
    truncated: bool
    truncation_reason: str | None = None
    cycle_analysis_scope: Literal["local_subgraph", "full_snapshot"] = "local_subgraph"


class GraphDependenciesResponse(BaseModel):
    """Paginated direct and transitive dependencies or dependents for a node."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    root_node: GraphNodeItem
    direction: Literal["outgoing", "incoming"]
    depth: int
    total: int
    limit: int
    offset: int
    truncated: bool
    truncation_reason: str | None = None
    items: list[GraphNodeItem]
    edges: list[GraphEdgeItem]


class GraphPathResponse(BaseModel):
    """Shortest directed dependency path between two nodes."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    source_node: GraphNodeItem
    target_node: GraphNodeItem
    found: bool
    status: Literal["found", "not_found", "limit_reached"] = "not_found"
    truncated: bool = False
    termination_reason: str | None = Field(
        default=None,
        description=(
            "Reason path search stopped. Note: 'max_depth_reached' means no path was found "
            "within the requested max_depth, not necessarily that no path exists."
        ),
    )
    nodes_visited: int = 0
    edges_scanned: int = 0
    distance: int | None
    nodes: list[GraphNodeItem]
    edges: list[GraphEdgeItem]


class GraphImpactResponse(BaseModel):
    """Static change-impact blast radius analysis for a selected file or symbol."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    target_node: GraphNodeItem
    max_depth: int
    direct_dependents_count: int
    transitive_dependents_count: int
    affected_file_count: int
    total_internal_files: int
    blast_radius_ratio: float
    truncated: bool
    truncation_reason: str | None = None
    direct_dependents: list[GraphNodeItem]
    transitive_dependents: list[GraphNodeItem]
    edges: list[GraphEdgeItem]
    disclaimer: str


class GraphCycleComponentItem(BaseModel):
    """Single strongly connected dependency cycle."""

    cycle_id: str
    node_count: int
    edge_count: int
    nodes_truncated: bool = False
    edges_truncated: bool = False
    nodes: list[GraphNodeItem]
    edges: list[GraphEdgeItem]


class GraphCyclesResponse(BaseModel):
    """Paginated strongly connected dependency cycles for a snapshot."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    total: int
    limit: int
    offset: int
    cycle_analysis_scope: Literal["full_snapshot"] = "full_snapshot"
    truncated: bool = False
    truncation_reason: str | None = None
    items: list[GraphCycleComponentItem]


# --- Phase 5: Snapshot History, Retention & Webhook Schemas ---


class PaginatedSnapshotsResponse(BaseModel):
    """Paginated snapshot lineage and incremental diff history for a repository."""

    repository_id: uuid.UUID
    latest_snapshot_id: uuid.UUID | None
    items: list[SnapshotSummary]
    total: int
    limit: int
    offset: int


class SnapshotRetentionProtectRequest(BaseModel):
    """Toggle retention protection on a snapshot."""

    protected: bool


class SnapshotCleanupRequest(BaseModel):
    """Optional override parameters for manual snapshot retention cleanup."""

    retention_count: int | None = Field(default=None, ge=1, le=100)
    max_age_days: int | None = Field(default=None, ge=0, le=3650)


class SnapshotCleanupResponse(BaseModel):
    """Result of executing repository snapshot retention cleanup."""

    repository_id: uuid.UUID
    deleted_snapshot_ids: list[uuid.UUID]
    preserved_snapshot_ids: list[uuid.UUID]
    deleted_count: int
    preserved_count: int


class WebhookReceiptResponse(BaseModel):
    """Structured acknowledgement returned to GitHub webhook deliveries."""

    delivery_id: str
    event_type: str
    status: str
    status_reason: str | None = None
    repository_id: uuid.UUID | None = None
    indexing_job_id: uuid.UUID | None = None
    coalesced: bool = False
    queue_dispatched: bool = False


class WebhookDeliveryItem(BaseModel):
    """Non-secret webhook delivery audit log entry."""

    id: uuid.UUID
    delivery_id: str
    event_type: str
    repository_id: uuid.UUID | None
    repository_full_name: str
    branch_ref: str | None
    before_sha: str | None
    after_sha: str | None
    commit_timestamp: datetime | None
    signature_verified: bool
    status: str
    status_reason: str | None
    indexing_job_id: uuid.UUID | None
    payload_json: dict[str, Any]
    received_at: datetime
    processed_at: datetime | None

    @classmethod
    def from_orm_model(cls, item: WebhookDelivery) -> WebhookDeliveryItem:
        return cls(
            id=item.id,
            delivery_id=item.delivery_id,
            event_type=item.event_type,
            repository_id=item.repository_id,
            repository_full_name=item.repository_full_name,
            branch_ref=item.branch_ref,
            before_sha=item.before_sha,
            after_sha=item.after_sha,
            commit_timestamp=item.commit_timestamp,
            signature_verified=item.signature_verified,
            status=item.status,
            status_reason=item.status_reason,
            indexing_job_id=item.indexing_job_id,
            payload_json=dict(item.payload_json),
            received_at=item.received_at,
            processed_at=item.processed_at,
        )


class PaginatedWebhookDeliveriesResponse(BaseModel):
    """Paginated list of verified webhook deliveries for a repository."""

    repository_id: uuid.UUID
    items: list[WebhookDeliveryItem]
    total: int
    limit: int
    offset: int
