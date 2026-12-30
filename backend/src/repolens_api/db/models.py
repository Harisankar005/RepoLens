"""SQLAlchemy 2.0 ORM models for RepoLens Phase 2 persistence."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from repolens_api.db.base import Base, UnfixedVector, utcnow


class Repository(Base):
    """Canonical public GitHub repository registered in RepoLens."""

    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint("owner", "name", name="uq_repositories_owner_name"),
        Index("ix_repositories_updated_at", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    canonical_url: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    default_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    latest_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "snapshots.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_repositories_latest_snapshot",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    snapshots: Mapped[list[Snapshot]] = relationship(
        back_populates="repository",
        foreign_keys="Snapshot.repository_id",
        cascade="all, delete-orphan",
    )
    latest_snapshot: Mapped[Snapshot | None] = relationship(
        foreign_keys=[latest_snapshot_id],
        post_update=True,
    )
    jobs: Mapped[list[IndexingJob]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
    )


class Snapshot(Base):
    """Immutable commit-pinned indexed state of a repository."""

    __tablename__ = "snapshots"
    __table_args__ = (
        UniqueConstraint("id", "repository_id", name="uq_snapshots_id_repo"),
        CheckConstraint(
            "status IN ('indexing', 'completed', 'failed', 'cancelled')",
            name="ck_snapshots_status",
        ),
        CheckConstraint(
            "indexing_mode IN ('full', 'incremental', 'no_change')",
            name="ck_snapshots_indexing_mode",
        ),
        Index("ix_snapshots_repo_created", "repository_id", "created_at"),
        Index("ix_snapshots_repo_commit", "repository_id", "commit_sha"),
        Index("ix_snapshots_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    parent_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    branch_or_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="indexing")
    indexing_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="full")
    fallback_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    diff_summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    parser_config_version: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    symbol_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_node_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_edge_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_cyclic_node_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_file_cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_symbol_cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    graph_scc_computed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    total_source_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    clone_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    parse_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    graph_recompute_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    persist_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    repository: Mapped[Repository] = relationship(
        back_populates="snapshots",
        foreign_keys=[repository_id],
    )
    files: Mapped[list[IndexedFile]] = relationship(
        back_populates="snapshot",
        cascade="all, delete-orphan",
    )


class IndexedFile(Base):
    """Repository-relative source file metadata captured within a snapshot."""

    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("id", "snapshot_id", name="uq_files_id_snapshot"),
        UniqueConstraint("snapshot_id", "path", name="uq_files_snapshot_path"),
        CheckConstraint(
            "parse_status IN ('parsed_ast', 'parsed_fallback', 'partial_ast', 'failed', 'skipped')",
            name="ck_files_parse_status",
        ),
        Index("ix_files_snapshot_language", "snapshot_id", "language"),
        Index("ix_files_snapshot_parse_status", "snapshot_id", "parse_status"),
        Index("ix_files_content_sha256", "content_sha256"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    language: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    line_count: Mapped[int] = mapped_column(Integer, nullable=False)
    parse_status: Mapped[str] = mapped_column(String(32), nullable=False)
    parse_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    dependency_hints_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    snapshot: Mapped[Snapshot] = relationship(back_populates="files")
    chunks: Mapped[list[CodeChunk]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
    )
    symbols: Mapped[list[Symbol]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
    )


class CodeChunk(Base):
    """AST-aware or deterministic fallback source chunk with exact provenance.

    Line numbers (`start_line`, `end_line`) are 1-based inclusive.
    Byte offsets (`start_byte`, `end_byte`) are 0-based UTF-8 byte offsets
    where `start_byte` is inclusive and `end_byte` is exclusive.
    """

    __tablename__ = "code_chunks"
    __table_args__ = (
        UniqueConstraint("file_id", "chunk_index", name="uq_code_chunks_file_index"),
        UniqueConstraint("snapshot_id", "chunk_uid", name="uq_code_chunks_snapshot_uid"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="ck_code_chunks_lines"),
        CheckConstraint("start_byte >= 0 AND end_byte >= start_byte", name="ck_code_chunks_bytes"),
        Index("ix_code_chunks_snapshot_file", "snapshot_id", "file_id"),
        Index("ix_code_chunks_file_line", "file_id", "start_line"),
        Index("ix_code_chunks_content_sha256", "content_sha256"),
        Index("ix_code_chunks_snapshot_qualified_name", "snapshot_id", "qualified_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    chunk_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source_text: Mapped[str] = mapped_column(Text, nullable=False)
    lexical_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunk_type: Mapped[str] = mapped_column(String(64), nullable=False)
    qualified_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    start_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    end_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    embedding: Mapped[Any | None] = mapped_column(UnfixedVector(), nullable=True)
    search_tsv: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    file: Mapped[IndexedFile] = relationship(back_populates="chunks")


class Symbol(Base):
    """Extracted language symbol declaration (function, class, method, interface, etc.)."""

    __tablename__ = "symbols"
    __table_args__ = (
        UniqueConstraint("id", "snapshot_id", name="uq_symbols_id_snapshot"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="ck_symbols_lines"),
        CheckConstraint("start_byte >= 0 AND end_byte >= start_byte", name="ck_symbols_bytes"),
        Index("ix_symbols_snapshot_type", "snapshot_id", "symbol_type"),
        Index("ix_symbols_snapshot_name", "snapshot_id", "name"),
        Index("ix_symbols_snapshot_qualified_name", "snapshot_id", "qualified_name"),
        Index("ix_symbols_file_line", "file_id", "start_line"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    qualified_name: Mapped[str] = mapped_column(String(512), nullable=False)
    symbol_type: Mapped[str] = mapped_column(String(64), nullable=False)
    scope: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    docstring: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    start_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    end_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    file: Mapped[IndexedFile] = relationship(back_populates="symbols")


class DependencyEdge(Base):
    """Schema prepared for Phase 4 structural dependency graph extraction."""

    __tablename__ = "dependency_edges"
    __table_args__ = (
        Index("ix_dependency_edges_snapshot_type", "snapshot_id", "edge_type"),
        Index("ix_dependency_edges_source_file", "source_file_id"),
        Index("ix_dependency_edges_target_file", "target_file_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    source_file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    target_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="SET NULL"), nullable=True
    )
    source_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id", ondelete="SET NULL"), nullable=True
    )
    target_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id", ondelete="SET NULL"), nullable=True
    )
    edge_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_identifier: Mapped[str] = mapped_column(String(512), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class IndexingJob(Base):
    """Authoritative PostgreSQL state for asynchronous indexing jobs."""

    __tablename__ = "indexing_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_indexing_jobs_status",
        ),
        CheckConstraint(
            "indexing_mode IN ('auto', 'full', 'incremental', 'no_change')",
            name="ck_indexing_jobs_indexing_mode",
        ),
        CheckConstraint(
            "trigger_source IN ('manual', 'webhook', 'scheduled')",
            name="ck_indexing_jobs_trigger_source",
        ),
        Index(
            "uq_indexing_jobs_running_repo",
            "repository_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "uq_indexing_jobs_queued_repo",
            "repository_id",
            unique=True,
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_indexing_jobs_status_retry", "status", "next_retry_at"),
        Index("ix_indexing_jobs_status_heartbeat", "status", "heartbeat_at"),
        Index("ix_indexing_jobs_repo_created", "repository_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="SET NULL"), nullable=True
    )
    base_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="SET NULL"), nullable=True
    )
    requested_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resolved_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    indexing_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="auto")
    trigger_source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    webhook_delivery_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "webhook_deliveries.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_indexing_jobs_webhook_delivery",
        ),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    current_stage: Mapped[str] = mapped_column(String(64), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    discovered_files: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_files: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    produced_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    extracted_symbols: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reused_files: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reparsed_files: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reused_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recomputed_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reused_embeddings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fallback_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    coalesced_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    repository: Mapped[Repository] = relationship(back_populates="jobs")
    snapshot: Mapped[Snapshot | None] = relationship(foreign_keys=[snapshot_id])


class WebhookDelivery(Base):
    """Durable record of signature-verified GitHub webhook deliveries and deduplication."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('accepted', 'ignored', 'coalesced', 'out_of_order', "
            "'duplicate', 'rejected')",
            name="ck_webhook_deliveries_status",
        ),
        Index("ix_webhook_deliveries_repo_received", "repository_id", "received_at"),
        Index("ix_webhook_deliveries_event_status", "event_type", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    delivery_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    repository_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=True
    )
    repository_full_name: Mapped[str] = mapped_column(String(256), nullable=False)
    branch_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    before_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    after_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commit_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    signature_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    indexing_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("indexing_jobs.id", ondelete="SET NULL"), nullable=True
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SnapshotRetentionPin(Base):
    """Mutable retention pin metadata stored separately from immutable snapshots."""

    __tablename__ = "snapshot_retention_pins"

    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    pinned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ChunkEmbedding(Base):
    """Versioned, model-scoped vector embedding for a single immutable CodeChunk."""

    __tablename__ = "chunk_embeddings"
    __table_args__ = (
        UniqueConstraint(
            "chunk_id",
            "model_name",
            "dimensions",
            "config_version",
            name="uq_chunk_embeddings_space",
        ),
        CheckConstraint(
            "dimensions >= 128 AND dimensions <= 3072",
            name="ck_chunk_embeddings_dimensions",
        ),
        Index(
            "ix_chunk_embeddings_snapshot_space",
            "snapshot_id",
            "model_name",
            "dimensions",
            "config_version",
        ),
        Index(
            "ix_chunk_embeddings_cache_lookup",
            "input_hash",
            "model_name",
            "dimensions",
            "config_version",
        ),
        Index("ix_chunk_embeddings_repo_snapshot", "repository_id", "snapshot_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("code_chunks.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    config_version: Mapped[str] = mapped_column(String(64), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[Any] = mapped_column(UnfixedVector(), nullable=False)
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    chunk: Mapped[CodeChunk] = relationship()


class EmbeddingJob(Base):
    """Authoritative PostgreSQL state for resumable, fenced embedding jobs."""

    __tablename__ = "embedding_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_embedding_jobs_status",
        ),
        CheckConstraint(
            "dimensions >= 128 AND dimensions <= 3072",
            name="ck_embedding_jobs_dimensions",
        ),
        Index(
            "uq_embedding_jobs_active_snapshot_space",
            "snapshot_id",
            "model_name",
            "dimensions",
            "config_version",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("ix_embedding_jobs_status_retry", "status", "next_retry_at"),
        Index("ix_embedding_jobs_status_heartbeat", "status", "heartbeat_at"),
        Index("ix_embedding_jobs_repo_created", "repository_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    config_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    current_stage: Mapped[str] = mapped_column(String(64), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    eligible_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    embedded_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unique_inputs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    provider_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    repository: Mapped[Repository] = relationship()
    snapshot: Mapped[Snapshot] = relationship()


class SnapshotEmbeddingState(Base):
    """Authoritative per-snapshot embedding readiness metadata without mutating snapshots."""

    __tablename__ = "snapshot_embedding_states"
    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "model_name",
            "dimensions",
            "config_version",
            name="uq_snapshot_embedding_states_space",
        ),
        CheckConstraint(
            "status IN ('not_started', 'in_progress', 'ready', 'partial', 'failed')",
            name="ck_snapshot_embedding_states_status",
        ),
        Index("ix_snapshot_embedding_states_repo", "repository_id", "snapshot_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    config_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="not_started")
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    embedded_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("embedding_jobs.id", ondelete="SET NULL"), nullable=True
    )
    last_error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class GraphNode(Base):
    """Snapshot-scoped dependency graph node (file, symbol, external module, or unresolved)."""

    __tablename__ = "graph_nodes"
    __table_args__ = (
        UniqueConstraint("id", "snapshot_id", name="uq_graph_nodes_id_snapshot"),
        UniqueConstraint("snapshot_id", "node_key", name="uq_graph_nodes_snapshot_key"),
        CheckConstraint(
            "node_type IN ('file', 'symbol', 'external_module', 'unresolved')",
            name="ck_graph_nodes_type",
        ),
        CheckConstraint(
            "in_degree >= 0 AND out_degree >= 0",
            name="ck_graph_nodes_degrees",
        ),
        CheckConstraint(
            "(node_type = 'external_module' AND is_external AND NOT is_unresolved) "
            "OR (node_type = 'unresolved' AND is_unresolved AND NOT is_external) "
            "OR (node_type IN ('file', 'symbol') AND NOT is_external AND NOT is_unresolved)",
            name="ck_graph_nodes_kind_consistency",
        ),
        ForeignKeyConstraint(
            ["snapshot_id", "repository_id"],
            ["snapshots.id", "snapshots.repository_id"],
            ondelete="CASCADE",
            name="fk_graph_nodes_snapshot_repo",
        ),
        ForeignKeyConstraint(
            ["file_id", "snapshot_id"],
            ["files.id", "files.snapshot_id"],
            ondelete="CASCADE",
            name="fk_graph_nodes_file_snapshot",
        ),
        ForeignKeyConstraint(
            ["symbol_id", "snapshot_id"],
            ["symbols.id", "symbols.snapshot_id"],
            ondelete="CASCADE",
            name="fk_graph_nodes_symbol_snapshot",
        ),
        Index("ix_graph_nodes_snapshot_type", "snapshot_id", "node_type"),
        Index("ix_graph_nodes_snapshot_file", "snapshot_id", "file_id"),
        Index("ix_graph_nodes_snapshot_symbol", "snapshot_id", "symbol_id"),
        Index("ix_graph_nodes_snapshot_in_degree", "snapshot_id", "in_degree"),
        Index("ix_graph_nodes_repo_snapshot", "repository_id", "snapshot_id"),
        Index(
            "ix_graph_nodes_snapshot_scc",
            "snapshot_id",
            "scc_id",
            postgresql_where=text("scc_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    node_key: Mapped[str] = mapped_column(String(640), nullable=False)
    node_type: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(512), nullable=False)
    qualified_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=True
    )
    symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id", ondelete="CASCADE"), nullable=True
    )
    file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    start_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    end_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_external: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_unresolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    in_degree: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    out_degree: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    scc_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class GraphEdge(Base):
    """Snapshot-scoped directed dependency edge with resolution status and line provenance."""

    __tablename__ = "graph_edges"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "edge_uid", name="uq_graph_edges_snapshot_uid"),
        CheckConstraint(
            "edge_type IN ('imports', 'calls', 'inherits', 'implements')",
            name="ck_graph_edges_type",
        ),
        CheckConstraint(
            "target_kind IN ('internal', 'external', 'unresolved')",
            name="ck_graph_edges_target_kind",
        ),
        CheckConstraint(
            "resolution_status IN "
            "('resolved_internal', 'resolved_external', 'ambiguous', 'unresolved')",
            name="ck_graph_edges_resolution_status",
        ),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_graph_edges_confidence",
        ),
        ForeignKeyConstraint(
            ["snapshot_id", "repository_id"],
            ["snapshots.id", "snapshots.repository_id"],
            ondelete="CASCADE",
            name="fk_graph_edges_snapshot_repo",
        ),
        ForeignKeyConstraint(
            ["source_node_id", "snapshot_id"],
            ["graph_nodes.id", "graph_nodes.snapshot_id"],
            ondelete="CASCADE",
            name="fk_graph_edges_source_node_snapshot",
        ),
        ForeignKeyConstraint(
            ["target_node_id", "snapshot_id"],
            ["graph_nodes.id", "graph_nodes.snapshot_id"],
            ondelete="CASCADE",
            name="fk_graph_edges_target_node_snapshot",
        ),
        ForeignKeyConstraint(
            ["source_file_id", "snapshot_id"],
            ["files.id", "files.snapshot_id"],
            ondelete="CASCADE",
            name="fk_graph_edges_source_file_snapshot",
        ),
        ForeignKeyConstraint(
            ["target_file_id", "snapshot_id"],
            ["files.id", "files.snapshot_id"],
            ondelete="SET NULL (target_file_id)",
            name="fk_graph_edges_target_file_snapshot",
        ),
        ForeignKeyConstraint(
            ["source_symbol_id", "snapshot_id"],
            ["symbols.id", "symbols.snapshot_id"],
            ondelete="SET NULL (source_symbol_id)",
            name="fk_graph_edges_source_symbol_snapshot",
        ),
        ForeignKeyConstraint(
            ["target_symbol_id", "snapshot_id"],
            ["symbols.id", "symbols.snapshot_id"],
            ondelete="SET NULL (target_symbol_id)",
            name="fk_graph_edges_target_symbol_snapshot",
        ),
        Index("ix_graph_edges_snapshot_source", "snapshot_id", "source_node_id"),
        Index("ix_graph_edges_snapshot_target", "snapshot_id", "target_node_id"),
        Index("ix_graph_edges_snapshot_type", "snapshot_id", "edge_type"),
        Index("ix_graph_edges_snapshot_kind", "snapshot_id", "target_kind"),
        Index("ix_graph_edges_snapshot_source_file", "snapshot_id", "source_file_id"),
        Index("ix_graph_edges_snapshot_target_file", "snapshot_id", "target_file_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    edge_uid: Mapped[str] = mapped_column(String(64), nullable=False)
    source_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("graph_nodes.id", ondelete="CASCADE"), nullable=False
    )
    target_node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("graph_nodes.id", ondelete="CASCADE"), nullable=False
    )
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=True
    )
    target_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="SET NULL"), nullable=True
    )
    source_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id", ondelete="SET NULL"), nullable=True
    )
    target_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("symbols.id", ondelete="SET NULL"), nullable=True
    )
    edge_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    resolution_status: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    target_identifier: Mapped[str] = mapped_column(String(512), nullable=False)
    source_start_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_end_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidence_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
