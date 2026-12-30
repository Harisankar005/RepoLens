"""Hybrid retrieval orchestrator combining dense vector and lexical search via RRF."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from typing import Literal

from repolens_api.ai.embeddings import EmbeddingProvider
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ValidationError
from repolens_api.db.session import Database
from repolens_api.retrieval.dense import dense_search_chunks
from repolens_api.retrieval.fusion import reciprocal_rank_fusion
from repolens_api.retrieval.lexical import lexical_search_chunks
from repolens_api.retrieval.models import (
    RetrievalFilters,
    RetrievalMode,
    RetrievalResult,
    RetrievedChunk,
    VectorSearchMode,
)


class HybridRetriever:
    """Executes dense-only, lexical-only, or RRF hybrid retrieval against a repository snapshot."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._embedding_provider = embedding_provider

    async def retrieve(
        self,
        *,
        repository_id: uuid.UUID,
        snapshot_id: uuid.UUID,
        commit_sha: str,
        query: str,
        mode: RetrievalMode = "hybrid",
        top_k: int = 10,
        vector_search_mode: VectorSearchMode = "hnsw",
        filters: RetrievalFilters | None = None,
        query_task: Literal["search", "qa"] = "search",
        dense_candidates: int | None = None,
        lexical_candidates: int | None = None,
    ) -> RetrievalResult:
        """Retrieve ranked code chunks for a query within a single pinned snapshot."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValidationError("Search query must not be empty.", code="empty_query")

        total_started = time.perf_counter()
        query_embedding_ms = 0.0
        dense_db_ms = 0.0
        lexical_db_ms = 0.0
        fusion_ms = 0.0

        dense_results: list[RetrievedChunk] = []
        lexical_results: list[RetrievedChunk] = []
        hnsw_fallback_used = False

        dense_k = max(top_k, dense_candidates or self._settings.rag_dense_candidates)
        lexical_k = max(top_k, lexical_candidates or self._settings.rag_lexical_candidates)

        used_model: str | None = None
        used_dims: int | None = None
        used_cfg: str | None = None

        if mode in {"dense", "hybrid"}:
            provider = self._embedding_provider
            if provider is None:
                raise ValidationError(
                    "Embedding provider is required for dense or hybrid retrieval.",
                    code="embedding_provider_unavailable",
                )
            used_model = provider.model_name
            used_dims = provider.dimensions
            used_cfg = provider.config_version

            emb_started = time.perf_counter()
            query_emb = await provider.embed_query(
                cleaned_query,
                task=query_task,
            )
            query_embedding_ms = round((time.perf_counter() - emb_started) * 1000.0, 2)

            dense_started = time.perf_counter()
            target_dense_k = top_k if mode == "dense" else dense_k
            dense_results, hnsw_fallback_used = await self._db.run_in_session(
                lambda session: dense_search_chunks(
                    session,
                    repository_id=repository_id,
                    snapshot_id=snapshot_id,
                    query_vector=query_emb.vector,
                    model_name=provider.model_name,
                    dimensions=provider.dimensions,
                    config_version=provider.config_version,
                    top_k=target_dense_k,
                    vector_search_mode=vector_search_mode,
                    hnsw_ef_search=self._settings.rag_hnsw_ef_search,
                    filters=filters,
                )
            )
            dense_db_ms = round((time.perf_counter() - dense_started) * 1000.0, 2)

        if mode in {"lexical", "hybrid"}:
            lex_started = time.perf_counter()
            target_lex_k = top_k if mode == "lexical" else lexical_k
            lexical_results = await self._db.run_in_session(
                lambda session: lexical_search_chunks(
                    session,
                    repository_id=repository_id,
                    snapshot_id=snapshot_id,
                    query=cleaned_query,
                    top_k=target_lex_k,
                    filters=filters,
                )
            )
            lexical_db_ms = round((time.perf_counter() - lex_started) * 1000.0, 2)

        fuse_started = time.perf_counter()
        if mode == "hybrid":
            final_chunks = reciprocal_rank_fusion(
                dense_results,
                lexical_results,
                rrf_k=self._settings.rag_rrf_k,
                top_k=top_k,
            )
        elif mode == "dense":
            final_chunks = [
                replace(c, fused_rank=idx) for idx, c in enumerate(dense_results[:top_k], start=1)
            ]
        else:
            final_chunks = [
                replace(c, fused_rank=idx) for idx, c in enumerate(lexical_results[:top_k], start=1)
            ]
        fusion_ms = round((time.perf_counter() - fuse_started) * 1000.0, 2)
        total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)

        return RetrievalResult(
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            mode=mode,
            vector_search_mode=vector_search_mode,
            rrf_k=self._settings.rag_rrf_k,
            model_name=used_model,
            dimensions=used_dims,
            config_version=used_cfg,
            chunks=final_chunks,
            query_embedding_ms=query_embedding_ms,
            dense_db_ms=dense_db_ms,
            lexical_db_ms=lexical_db_ms,
            fusion_ms=fusion_ms,
            total_ms=total_ms,
            dense_candidate_count=len(dense_results),
            lexical_candidate_count=len(lexical_results),
            hnsw_fallback_used=hnsw_fallback_used,
        )
