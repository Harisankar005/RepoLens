"""Dense cosine-similarity retrieval using pgvector (HNSW and exact baseline)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from repolens_api.core.exceptions import EmbeddingNotReadyError, ValidationError
from repolens_api.db.embedding_store import format_pgvector_literal
from repolens_api.db.models import ChunkEmbedding, CodeChunk, IndexedFile
from repolens_api.retrieval.models import RetrievalFilters, RetrievedChunk, VectorSearchMode

HNSW_INDEXED_DIMENSIONS = frozenset({768, 1536})


def _count_eligible_embedded_chunks(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
    filters: RetrievalFilters | None,
) -> int:
    stmt = (
        select(func.count(ChunkEmbedding.id))
        .join(CodeChunk, ChunkEmbedding.chunk_id == CodeChunk.id)
        .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
        .where(
            ChunkEmbedding.repository_id == repository_id,
            ChunkEmbedding.snapshot_id == snapshot_id,
            ChunkEmbedding.model_name == model_name,
            ChunkEmbedding.dimensions == dimensions,
            ChunkEmbedding.config_version == config_version,
        )
    )
    if filters is not None:
        if filters.language:
            stmt = stmt.where(IndexedFile.language == filters.language)
        if filters.path_prefix:
            stmt = stmt.where(IndexedFile.path.ilike(f"{filters.path_prefix.lstrip('/')}%"))
        if filters.symbol_type:
            stmt = stmt.where(
                text(
                    """
                    EXISTS (
                        SELECT 1 FROM symbols sym_f
                        WHERE sym_f.file_id = code_chunks.file_id
                          AND sym_f.snapshot_id = code_chunks.snapshot_id
                          AND sym_f.symbol_type = :filter_symbol_type
                          AND sym_f.start_line <= code_chunks.end_line
                          AND sym_f.end_line >= code_chunks.start_line
                    )
                    """
                ).bindparams(filter_symbol_type=filters.symbol_type)
            )
    return int(session.scalar(stmt) or 0)


def _execute_vector_query(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    qvec_literal: str,
    model_name: str,
    dimensions: int,
    config_version: str,
    top_k: int,
    use_hnsw_cast: bool,
    filters: RetrievalFilters | None,
) -> list[RetrievedChunk]:
    filter_clauses: list[str] = []
    params: dict[str, Any] = {
        "repository_id": repository_id,
        "snapshot_id": snapshot_id,
        "qvec": qvec_literal,
        "model_name": model_name,
        "dimensions": dimensions,
        "config_version": config_version,
        "limit_val": max(1, top_k),
    }
    if filters is not None:
        if filters.language:
            filter_clauses.append("AND f.language = :filter_language")
            params["filter_language"] = filters.language
        if filters.path_prefix:
            filter_clauses.append("AND f.path ILIKE :filter_path_prefix")
            params["filter_path_prefix"] = f"{filters.path_prefix.lstrip('/')}%"
        if filters.symbol_type:
            filter_clauses.append(
                """
                AND EXISTS (
                    SELECT 1 FROM symbols sym_f
                    WHERE sym_f.file_id = cc.file_id
                      AND sym_f.snapshot_id = cc.snapshot_id
                      AND sym_f.symbol_type = :filter_symbol_type
                      AND sym_f.start_line <= cc.end_line
                      AND sym_f.end_line >= cc.start_line
                )
                """
            )
            params["filter_symbol_type"] = filters.symbol_type

    extra_filters_sql = "\n".join(filter_clauses)

    if use_hnsw_cast and dimensions in HNSW_INDEXED_DIMENSIONS:
        dist_expr = f"(ce.embedding::vector({dimensions})) <=> CAST(:qvec AS vector({dimensions}))"
        dim_clause = f"AND ce.dimensions = {int(dimensions)}"
    else:
        dist_expr = "ce.embedding <=> CAST(:qvec AS vector)"
        dim_clause = "AND ce.dimensions = :dimensions"

    sql = text(
        f"""
        SELECT
            cc.id AS chunk_id,
            cc.snapshot_id,
            ce.repository_id,
            cc.file_id,
            cc.chunk_uid,
            f.path AS file_path,
            f.language,
            cc.chunk_type,
            cc.qualified_name,
            cc.start_line,
            cc.end_line,
            cc.start_byte,
            cc.end_byte,
            cc.source_text,
            cc.content_sha256,
            cc.char_count,
            ({dist_expr}) AS cosine_distance
        FROM chunk_embeddings ce
        JOIN code_chunks cc ON ce.chunk_id = cc.id
        JOIN files f ON cc.file_id = f.id
        WHERE ce.repository_id = :repository_id
          AND ce.snapshot_id = :snapshot_id
          AND ce.model_name = :model_name
          {dim_clause}
          AND ce.config_version = :config_version
          {extra_filters_sql}
        ORDER BY ({dist_expr}) ASC, f.path ASC, cc.start_line ASC, cc.chunk_uid ASC
        LIMIT :limit_val
        """
    )

    rows = session.execute(sql, params).all()
    results: list[RetrievedChunk] = []
    for idx, row in enumerate(rows, start=1):
        distance = float(row[16])
        similarity = max(-1.0, min(1.0, 1.0 - distance))
        results.append(
            RetrievedChunk(
                chunk_id=row[0],
                snapshot_id=row[1],
                repository_id=row[2],
                file_id=row[3],
                chunk_uid=str(row[4]),
                file_path=str(row[5]),
                language=str(row[6]),
                chunk_type=str(row[7]),
                qualified_name=str(row[8]) if row[8] is not None else None,
                start_line=int(row[9]),
                end_line=int(row[10]),
                start_byte=int(row[11]),
                end_byte=int(row[12]),
                source_text=str(row[13]),
                content_sha256=str(row[14]),
                char_count=int(row[15]),
                dense_rank=idx,
                dense_score=round(similarity, 6),
                retrieval_sources=("dense",),
            )
        )
    return results


def dense_search_chunks(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    query_vector: Sequence[float],
    model_name: str,
    dimensions: int,
    config_version: str,
    top_k: int,
    vector_search_mode: VectorSearchMode = "hnsw",
    hnsw_ef_search: int = 80,
    filters: RetrievalFilters | None = None,
) -> tuple[list[RetrievedChunk], bool]:
    """Run model-compatible cosine vector search (HNSW or exact baseline) with isolation."""
    if len(query_vector) != dimensions:
        raise ValidationError(
            f"Query vector dimension {len(query_vector)} does not match expected {dimensions}.",
            code="embedding_dimension_mismatch",
        )

    total_snapshot_embeddings = int(
        session.scalar(
            select(func.count(ChunkEmbedding.id)).where(
                ChunkEmbedding.repository_id == repository_id,
                ChunkEmbedding.snapshot_id == snapshot_id,
                ChunkEmbedding.model_name == model_name,
                ChunkEmbedding.dimensions == dimensions,
                ChunkEmbedding.config_version == config_version,
            )
        )
        or 0
    )
    if total_snapshot_embeddings == 0:
        raise EmbeddingNotReadyError(
            f"No compatible embeddings exist for snapshot '{snapshot_id}' "
            f"({model_name}, {dimensions}d, {config_version}).",
            code="embedding_not_ready",
            details={
                "snapshot_id": str(snapshot_id),
                "model_name": model_name,
                "dimensions": dimensions,
                "config_version": config_version,
            },
        )

    qvec_literal = format_pgvector_literal(list(query_vector))
    limit_k = max(1, top_k)

    if vector_search_mode == "exact":
        session.execute(text("SET LOCAL enable_indexscan = off;"))
        session.execute(text("SET LOCAL enable_bitmapscan = off;"))
        return (
            _execute_vector_query(
                session,
                repository_id=repository_id,
                snapshot_id=snapshot_id,
                qvec_literal=qvec_literal,
                model_name=model_name,
                dimensions=dimensions,
                config_version=config_version,
                top_k=limit_k,
                use_hnsw_cast=False,
                filters=filters,
            ),
            False,
        )

    # HNSW approximate search with cross-repository post-filter starvation protection.
    ef_search = max(int(hnsw_ef_search), limit_k * 4)
    session.execute(text(f"SET LOCAL hnsw.ef_search = {ef_search};"))
    try:
        with session.begin_nested():
            session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order;"))
    except SQLAlchemyError:
        # pgvector < 0.8.0 lacks hnsw.iterative_scan; fallback below protects recall.
        pass

    hnsw_results = _execute_vector_query(
        session,
        repository_id=repository_id,
        snapshot_id=snapshot_id,
        qvec_literal=qvec_literal,
        model_name=model_name,
        dimensions=dimensions,
        config_version=config_version,
        top_k=limit_k,
        use_hnsw_cast=(dimensions in HNSW_INDEXED_DIMENSIONS),
        filters=filters,
    )

    eligible_count = (
        total_snapshot_embeddings
        if filters is None
        or (not filters.language and not filters.path_prefix and not filters.symbol_type)
        else _count_eligible_embedded_chunks(
            session,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            model_name=model_name,
            dimensions=dimensions,
            config_version=config_version,
            filters=filters,
        )
    )
    expected_min = min(limit_k, eligible_count)
    if len(hnsw_results) < expected_min:
        # Post-filter starvation occurred (e.g., global HNSW dominated by another repository):
        # fall back to exact snapshot-scoped scan so no valid target-repository results are omitted.
        session.execute(text("SET LOCAL enable_indexscan = off;"))
        session.execute(text("SET LOCAL enable_bitmapscan = off;"))
        exact_results = _execute_vector_query(
            session,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            qvec_literal=qvec_literal,
            model_name=model_name,
            dimensions=dimensions,
            config_version=config_version,
            top_k=limit_k,
            use_hnsw_cast=False,
            filters=filters,
        )
        return exact_results, True

    return hnsw_results, False
