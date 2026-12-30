"""Phase 3 embedding lifecycle, hybrid search, citation viewer, and SSE RAG endpoints."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy import asc, select
from sqlalchemy.orm import Session

from repolens_api.ai.embeddings import (
    EmbeddingProvider,
    build_embedding_provider,
    validate_embedding_config,
)
from repolens_api.api.dependencies import (
    get_database,
    get_generation_provider,
    get_job_queue,
)
from repolens_api.api.schemas import (
    AskRequest,
    AskResponse,
    ChunkDetailResponse,
    CitationItem,
    EmbeddingJobSubmissionResponse,
    EmbeddingJobSummary,
    EmbeddingStatusResponse,
    EmbedRepositoryRequest,
    GenerationUsageItem,
    SearchRequest,
    SearchResponse,
    SearchResultItem,
)
from repolens_api.core.config import Settings, get_settings
from repolens_api.core.exceptions import (
    ConflictError,
    NotFoundError,
    RepoLensError,
    sanitize_error_message,
)
from repolens_api.db.embedding_store import (
    count_snapshot_embeddings,
    create_embedding_job,
    get_embedding_job,
    get_latest_embedding_job_for_snapshot,
    get_snapshot_embedding_state,
    request_embedding_job_cancellation,
)
from repolens_api.db.models import CodeChunk, IndexedFile, Repository, Snapshot
from repolens_api.db.repository_store import get_repository
from repolens_api.db.session import Database
from repolens_api.rag.generator import GenerationProvider
from repolens_api.rag.service import RagService
from repolens_api.retrieval.fusion import build_github_permalink
from repolens_api.retrieval.models import RetrievalFilters
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker.queue import RedisJobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["retrieval-rag"])


def _resolve_completed_snapshot(
    session: Session,
    *,
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID | None,
) -> tuple[Repository, Snapshot]:
    repo = get_repository(session, repo_id)
    if repo is None:
        raise NotFoundError(
            f"Repository '{repo_id}' was not found.",
            code="repository_not_found",
        )
    target_id = snapshot_id or repo.latest_snapshot_id
    if target_id is None:
        raise ConflictError(
            f"Repository '{repo.owner}/{repo.name}' has no completed snapshot yet.",
            code="snapshot_not_ready",
            details={"repository_id": str(repo_id)},
        )
    snap = session.scalar(
        select(Snapshot).where(Snapshot.id == target_id, Snapshot.repository_id == repo_id)
    )
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{target_id}' was not found for repository '{repo_id}'.",
            code="snapshot_not_found",
        )
    if snap.status != "completed":
        raise ConflictError(
            f"Snapshot '{snap.id}' is in state '{snap.status}', not 'completed'.",
            code="snapshot_not_ready",
            details={"snapshot_id": str(snap.id), "status": snap.status},
        )
    return repo, snap


def _resolve_optional_embedding_provider(
    request: Request,
    settings: Settings,
    *,
    mode: str,
) -> EmbeddingProvider | None:
    if mode == "lexical":
        return None
    cached: EmbeddingProvider | None = getattr(request.app.state, "embedding_provider", None)
    if cached is not None:
        return cached
    provider = build_embedding_provider(settings)
    request.app.state.embedding_provider = provider
    return provider


@router.post(
    "/repositories/{repo_id}/embed",
    response_model=EmbeddingJobSubmissionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue an asynchronous, resumable embedding job for a completed snapshot",
)
async def trigger_repository_embedding(
    repo_id: uuid.UUID,
    request: Request,
    payload: EmbedRepositoryRequest | None = None,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> EmbeddingJobSubmissionResponse:
    """Validate configuration and queue snapshot chunk embedding generation."""
    validate_embedding_config(settings.embedding_model, settings.embedding_dimensions)
    # Fail fast with 503 if Gemini provider is selected without credentials.
    _resolve_optional_embedding_provider(request, settings, mode="dense")

    requested_snapshot_id = payload.snapshot_id if payload else None

    def _create(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(
            session, repo_id=repo_id, snapshot_id=requested_snapshot_id
        )
        job = create_embedding_job(
            session,
            repository_id=repo.id,
            snapshot_id=snap.id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
            max_attempts=settings.job_max_attempts,
        )
        return repo, snap, job

    repo, snap, job = await db.run_in_session(_create)

    queue_dispatched = False
    try:
        await queue.ensure_consumer_group()
        await queue.enqueue_embedding_job(job.id)
        queue_dispatched = True
    except (RedisError, OSError) as exc:
        logger.warning(
            "Embedding job persisted to Postgres but Redis dispatch failed; "
            "worker reconciliation will pick it up",
            extra={"job_id": str(job.id), "error_type": type(exc).__name__},
        )

    return EmbeddingJobSubmissionResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        job=EmbeddingJobSummary.from_orm_model(job),
        queue_dispatched=queue_dispatched,
    )


@router.get(
    "/repositories/{repo_id}/embedding-status",
    response_model=EmbeddingStatusResponse,
    summary="Inspect repository indexing readiness vs. model-compatible embedding readiness",
)
async def get_repository_embedding_status(
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> EmbeddingStatusResponse:
    """Return authoritative indexing and embedding readiness metadata."""

    def _fetch(session: Session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        target_snap_id = snapshot_id or repo.latest_snapshot_id
        if target_snap_id is None:
            return repo, None, None, None, 0
        snap = session.scalar(
            select(Snapshot).where(Snapshot.id == target_snap_id, Snapshot.repository_id == repo.id)
        )
        if snap is None:
            raise NotFoundError(
                f"Snapshot '{target_snap_id}' was not found for repository '{repo_id}'.",
                code="snapshot_not_found",
            )
        state = get_snapshot_embedding_state(
            session,
            snapshot_id=snap.id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
        )
        latest_job = get_latest_embedding_job_for_snapshot(
            session,
            snapshot_id=snap.id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
        )
        embedded_count = count_snapshot_embeddings(
            session,
            snapshot_id=snap.id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
        )
        return repo, snap, state, latest_job, embedded_count

    repo, snap, state, latest_job, embedded_count = await db.run_in_session(_fetch)

    indexing_ready = snap is not None and snap.status == "completed"
    total_chunks = snap.chunk_count if snap is not None else 0

    emb_status: Literal["not_started", "in_progress", "ready", "partial", "failed"] = "not_started"
    if state is not None:
        if state.status == "in_progress":
            emb_status = "in_progress"
        elif state.status == "ready":
            emb_status = "ready"
        elif state.status == "partial":
            emb_status = "partial"
        elif state.status == "failed":
            emb_status = "failed"
    elif indexing_ready and total_chunks > 0 and embedded_count >= total_chunks:
        emb_status = "ready"
    elif embedded_count > 0:
        emb_status = "partial"

    if latest_job is not None and latest_job.status in {"queued", "running"}:
        emb_status = "in_progress"

    embedding_ready = bool(
        indexing_ready
        and (
            (total_chunks == 0 and emb_status == "ready")
            or (total_chunks > 0 and embedded_count >= total_chunks)
        )
    )

    return EmbeddingStatusResponse(
        repository_id=repo.id,
        indexing_ready=indexing_ready,
        latest_snapshot_id=repo.latest_snapshot_id,
        snapshot_id=snap.id if snap is not None else None,
        commit_sha=snap.commit_sha if snap is not None else None,
        embedding_ready=embedding_ready,
        embedding_status=emb_status,
        provider_name=settings.embedding_provider,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        config_version=settings.embedding_config_version,
        total_chunks=total_chunks,
        embedded_chunks=embedded_count,
        last_error_code=state.last_error_code if state is not None else None,
        last_error_message=state.last_error_message if state is not None else None,
        ready_at=state.ready_at if state is not None else None,
        latest_job=EmbeddingJobSummary.from_orm_model(latest_job) if latest_job else None,
    )


@router.get(
    "/embedding-jobs/{job_id}",
    response_model=EmbeddingJobSummary,
    summary="Get embedding job status, progress, and deduplication metrics",
)
async def get_embedding_job_status(
    job_id: uuid.UUID,
    db: Database = Depends(get_database),
) -> EmbeddingJobSummary:
    """Return authoritative embedding job state and usage telemetry."""
    job = await db.run_in_session(lambda session: get_embedding_job(session, job_id))
    if job is None:
        raise NotFoundError(f"Embedding job '{job_id}' was not found.", code="job_not_found")
    return EmbeddingJobSummary.from_orm_model(job)


@router.post(
    "/embedding-jobs/{job_id}/cancel",
    response_model=EmbeddingJobSummary,
    summary="Request cooperative cancellation of a queued or running embedding job",
)
async def cancel_embedding_job(
    job_id: uuid.UUID,
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> EmbeddingJobSummary:
    """Mark embedding job cancellation in PostgreSQL and notify active workers via Redis."""
    job = await db.run_in_session(
        lambda session: request_embedding_job_cancellation(session, job_id=job_id)
    )
    if job.status == "running":
        try:
            await queue.set_embedding_cancel_flag(job_id)
        except (RedisError, OSError) as exc:
            logger.warning(
                "Embedding cancellation recorded in Postgres; Redis signal failed",
                extra={"job_id": str(job_id), "error_type": type(exc).__name__},
            )
    return EmbeddingJobSummary.from_orm_model(job)


@router.post(
    "/repositories/{repo_id}/search",
    response_model=SearchResponse,
    summary="Search repository code using dense, lexical, or RRF hybrid retrieval",
)
async def search_repository(
    repo_id: uuid.UUID,
    payload: SearchRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> SearchResponse:
    """Execute snapshot-scoped dense, lexical, or RRF hybrid retrieval."""
    emb_provider = _resolve_optional_embedding_provider(request, settings, mode=payload.mode)

    repo, snap = await db.run_in_session(
        lambda session: _resolve_completed_snapshot(
            session, repo_id=repo_id, snapshot_id=payload.snapshot_id
        )
    )

    retriever = HybridRetriever(
        settings=settings,
        db=db,
        embedding_provider=emb_provider,
    )
    filters = RetrievalFilters(
        language=payload.language,
        path_prefix=payload.path_prefix,
        symbol_type=payload.symbol_type,
    )
    result = await retriever.retrieve(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        query=payload.query,
        mode=payload.mode,
        top_k=payload.top_k,
        vector_search_mode=payload.vector_search_mode,
        filters=filters,
        query_task="search",
    )

    return SearchResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        mode=result.mode,
        vector_search_mode=result.vector_search_mode,
        rrf_k=result.rrf_k,
        model_name=result.model_name,
        dimensions=result.dimensions,
        config_version=result.config_version,
        query_embedding_ms=result.query_embedding_ms,
        dense_db_ms=result.dense_db_ms,
        lexical_db_ms=result.lexical_db_ms,
        fusion_ms=result.fusion_ms,
        total_ms=result.total_ms,
        dense_candidate_count=result.dense_candidate_count,
        lexical_candidate_count=result.lexical_candidate_count,
        hnsw_fallback_used=result.hnsw_fallback_used,
        items=[
            SearchResultItem.from_retrieved(
                chunk,
                owner=repo.owner,
                name=repo.name,
                commit_sha=snap.commit_sha,
            )
            for chunk in result.chunks
        ],
    )


@router.post(
    "/repositories/{repo_id}/ask",
    response_model=AskResponse,
    summary="Ask a natural-language question with verified code citations",
)
async def ask_repository(
    repo_id: uuid.UUID,
    payload: AskRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    generator: GenerationProvider = Depends(get_generation_provider),
) -> AskResponse:
    """Answer a question grounded in retrieved repository chunks with verified citations."""
    emb_provider = _resolve_optional_embedding_provider(request, settings, mode=payload.mode)

    repo, snap = await db.run_in_session(
        lambda session: _resolve_completed_snapshot(
            session, repo_id=repo_id, snapshot_id=payload.snapshot_id
        )
    )

    retriever = HybridRetriever(
        settings=settings,
        db=db,
        embedding_provider=emb_provider,
    )
    rag = RagService(settings=settings, retriever=retriever, generator=generator, db=db)
    filters = RetrievalFilters(
        language=payload.language,
        path_prefix=payload.path_prefix,
        symbol_type=payload.symbol_type,
    )
    ans = await rag.ask(
        repository_id=repo.id,
        owner=repo.owner,
        name=repo.name,
        canonical_url=repo.canonical_url,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        question=payload.question,
        mode=payload.mode,
        top_k=payload.top_k,
        filters=filters,
    )

    return AskResponse(
        repository_id=ans.repository_id,
        snapshot_id=ans.snapshot_id,
        commit_sha=ans.commit_sha,
        question=ans.question,
        answer=ans.answer,
        insufficient_evidence=ans.insufficient_evidence,
        grounding_status=ans.grounding_status,
        repair_applied=ans.repair_applied,
        citations=[CitationItem.from_verified(c) for c in ans.citations],
        retrieved_chunks=[
            SearchResultItem.from_retrieved(
                chunk,
                owner=repo.owner,
                name=repo.name,
                commit_sha=snap.commit_sha,
            )
            for chunk in ans.retrieval.chunks
        ],
        model_name=ans.model_name,
        usage=GenerationUsageItem.from_usage(ans.usage),
        retrieval_ms=ans.retrieval.total_ms,
        generation_ms=ans.generation_ms,
        total_ms=ans.total_ms,
        graph_context_edges_count=ans.graph_context_edges_count,
    )


def _format_sse(event_type: str, payload: dict[str, object]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post(
    "/repositories/{repo_id}/ask/stream",
    summary="Stream a grounded repository Q&A response with verified citations over SSE",
)
async def ask_repository_stream(
    repo_id: uuid.UUID,
    payload: AskRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    generator: GenerationProvider = Depends(get_generation_provider),
) -> StreamingResponse:
    """Stream retrieval metadata, answer deltas, verified citations, and completion events."""
    emb_provider = _resolve_optional_embedding_provider(request, settings, mode=payload.mode)

    repo, snap = await db.run_in_session(
        lambda session: _resolve_completed_snapshot(
            session, repo_id=repo_id, snapshot_id=payload.snapshot_id
        )
    )

    retriever = HybridRetriever(
        settings=settings,
        db=db,
        embedding_provider=emb_provider,
    )
    rag = RagService(settings=settings, retriever=retriever, generator=generator, db=db)
    filters = RetrievalFilters(
        language=payload.language,
        path_prefix=payload.path_prefix,
        symbol_type=payload.symbol_type,
    )

    secrets = (
        (settings.gemini_api_key.get_secret_value().strip(),)
        if settings.gemini_api_key is not None
        else ()
    )

    async def _event_stream() -> AsyncIterator[str]:
        try:
            async for event in rag.ask_stream(
                repository_id=repo.id,
                owner=repo.owner,
                name=repo.name,
                canonical_url=repo.canonical_url,
                snapshot_id=snap.id,
                commit_sha=snap.commit_sha,
                question=payload.question,
                mode=payload.mode,
                top_k=payload.top_k,
                filters=filters,
            ):
                if await request.is_disconnected():
                    return
                yield _format_sse(event.event_type, event.payload)
        except RepoLensError as exc:
            yield _format_sse(
                "error",
                {
                    "code": exc.code,
                    "message": sanitize_error_message(exc.message, secrets=secrets),
                },
            )
        except Exception as exc:
            logger.exception(
                "Unhandled error during SSE Q&A stream",
                extra={"repository_id": str(repo_id), "error_type": type(exc).__name__},
            )
            yield _format_sse(
                "error",
                {
                    "code": "stream_error",
                    "message": sanitize_error_message(
                        f"Streaming failed ({type(exc).__name__}).", secrets=secrets
                    ),
                },
            )

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/repositories/{repo_id}/chunks/{chunk_id}",
    response_model=ChunkDetailResponse,
    summary="Retrieve an indexed chunk and adjacent context lines for citation inspection",
)
async def get_chunk_detail(
    repo_id: uuid.UUID,
    chunk_id: uuid.UUID,
    db: Database = Depends(get_database),
) -> ChunkDetailResponse:
    """Return a verified indexed chunk with surrounding file context and GitHub permalink."""

    def _fetch(session: Session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        row = session.execute(
            select(CodeChunk, IndexedFile, Snapshot)
            .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
            .join(Snapshot, CodeChunk.snapshot_id == Snapshot.id)
            .where(
                CodeChunk.id == chunk_id,
                Snapshot.repository_id == repo_id,
            )
        ).first()
        if row is None:
            raise NotFoundError(
                f"Chunk '{chunk_id}' was not found for repository '{repo_id}'.",
                code="chunk_not_found",
            )
        chunk, file_obj, snap = row[0], row[1], row[2]
        neighbors = list(
            session.scalars(
                select(CodeChunk)
                .where(
                    CodeChunk.file_id == file_obj.id,
                    CodeChunk.chunk_index.in_([chunk.chunk_index - 1, chunk.chunk_index + 1]),
                )
                .order_by(asc(CodeChunk.chunk_index))
            )
        )
        return repo, chunk, file_obj, snap, neighbors

    repo, chunk, file_obj, snap, neighbors = await db.run_in_session(_fetch)

    before_chunk = next((n for n in neighbors if n.chunk_index == chunk.chunk_index - 1), None)
    after_chunk = next((n for n in neighbors if n.chunk_index == chunk.chunk_index + 1), None)

    context_before = before_chunk.source_text if before_chunk is not None else None
    context_after = after_chunk.source_text if after_chunk is not None else None
    context_start_line = before_chunk.start_line if before_chunk is not None else chunk.start_line
    context_end_line = after_chunk.end_line if after_chunk is not None else chunk.end_line

    return ChunkDetailResponse(
        chunk_id=chunk.id,
        snapshot_id=snap.id,
        repository_id=repo.id,
        commit_sha=snap.commit_sha,
        file_id=file_obj.id,
        file_path=file_obj.path,
        language=file_obj.language,
        chunk_type=chunk.chunk_type,
        qualified_name=chunk.qualified_name,
        start_line=chunk.start_line,
        end_line=chunk.end_line,
        source_text=chunk.source_text,
        context_before=context_before,
        context_after=context_after,
        context_start_line=context_start_line,
        context_end_line=context_end_line,
        github_url=build_github_permalink(
            owner=repo.owner,
            name=repo.name,
            commit_sha=snap.commit_sha,
            file_path=file_obj.path,
            start_line=chunk.start_line,
            end_line=chunk.end_line,
        ),
    )
