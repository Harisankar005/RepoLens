"""Retrieval data models and score/rank telemetry types."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

RetrievalMode = Literal["hybrid", "dense", "lexical"]
VectorSearchMode = Literal["hnsw", "exact"]


@dataclass(frozen=True, slots=True)
class RetrievalFilters:
    """Optional snapshot-scoped metadata filters for retrieval."""

    language: str | None = None
    path_prefix: str | None = None
    symbol_type: str | None = None


@dataclass(slots=True)
class RetrievedChunk:
    """Retrieved source chunk with provenance and per-retriever/fused ranking telemetry."""

    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    file_id: uuid.UUID
    chunk_uid: str
    file_path: str
    language: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    source_text: str
    content_sha256: str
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
    retrieval_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Full retrieval output including ranked chunks and latency breakdown."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    mode: RetrievalMode
    vector_search_mode: VectorSearchMode
    rrf_k: int
    model_name: str | None
    dimensions: int | None
    config_version: str | None
    chunks: list[RetrievedChunk]
    query_embedding_ms: float
    dense_db_ms: float
    lexical_db_ms: float
    fusion_ms: float
    total_ms: float
    dense_candidate_count: int
    lexical_candidate_count: int
    hnsw_fallback_used: bool = False
