"""Typed Pydantic v2 request and response schemas for Phase 2 REST endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from repolens_api.db.base import utcnow
from repolens_api.db.models import IndexedFile, IndexingJob, Repository, Snapshot, Symbol
from repolens_api.db.repository_store import LanguageStat


class CreateRepositoryRequest(BaseModel):
    """Request body for submitting a public GitHub repository for indexing."""

    url: str = Field(..., min_length=1, max_length=512)
    branch_or_ref: str | None = Field(default=None, max_length=255)


class ReindexRepositoryRequest(BaseModel):
    """Optional request body for triggering a fresh full re-index."""

    branch_or_ref: str | None = Field(default=None, max_length=255)


class SnapshotSummary(BaseModel):
    """Immutable commit-pinned snapshot summary."""

    id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    branch_or_ref: str
    status: str
    parser_config_version: str
    chunk_config: dict[str, Any]
    file_count: int
    skipped_file_count: int
    failed_file_count: int
    chunk_count: int
    symbol_count: int
    total_source_bytes: int
    clone_duration_ms: float | None
    parse_duration_ms: float | None
    persist_duration_ms: float | None
    started_at: datetime
    completed_at: datetime | None
    created_at: datetime

    @classmethod
    def from_orm_model(cls, snap: Snapshot) -> SnapshotSummary:
        return cls(
            id=snap.id,
            repository_id=snap.repository_id,
            commit_sha=snap.commit_sha,
            branch_or_ref=snap.branch_or_ref,
            status=snap.status,
            parser_config_version=snap.parser_config_version,
            chunk_config=dict(snap.chunk_config),
            file_count=snap.file_count,
            skipped_file_count=snap.skipped_file_count,
            failed_file_count=snap.failed_file_count,
            chunk_count=snap.chunk_count,
            symbol_count=snap.symbol_count,
            total_source_bytes=snap.total_source_bytes,
            clone_duration_ms=snap.clone_duration_ms,
            parse_duration_ms=snap.parse_duration_ms,
            persist_duration_ms=snap.persist_duration_ms,
            started_at=snap.started_at,
            completed_at=snap.completed_at,
            created_at=snap.created_at,
        )


class JobSummary(BaseModel):
    """Indexing job lifecycle status and live pipeline progress."""

    id: uuid.UUID
    repository_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    requested_ref: str | None
    resolved_commit_sha: str | None
    status: str
    current_stage: str
    attempt_count: int
    max_attempts: int
    cancel_requested: bool
    discovered_files: int
    processed_files: int
    produced_chunks: int
    extracted_symbols: int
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
            requested_ref=job.requested_ref,
            resolved_commit_sha=job.resolved_commit_sha,
            status=job.status,
            current_stage=job.current_stage,
            attempt_count=job.attempt_count,
            max_attempts=job.max_attempts,
            cancel_requested=job.cancel_requested,
            discovered_files=job.discovered_files,
            processed_files=job.processed_files,
            produced_chunks=job.produced_chunks,
            extracted_symbols=job.extracted_symbols,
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
