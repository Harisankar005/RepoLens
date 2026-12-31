"""Authoritative PostgreSQL persistence for embedding jobs, vectors, and readiness."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import asc, desc, func, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from repolens_api.core.exceptions import (
    BudgetExceededError,
    ConflictError,
    NotFoundError,
    StaleAttemptError,
)
from repolens_api.db.base import utcnow
from repolens_api.db.models import (
    ChunkEmbedding,
    CodeChunk,
    EmbeddingJob,
    IndexedFile,
    Repository,
    SnapshotEmbeddingState,
)


@dataclass(frozen=True, slots=True)
class ChunkForEmbedding:
    """Immutable code chunk slice prepared for embedding generation."""

    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    file_path: str
    language: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    source_text: str


@dataclass(frozen=True, slots=True)
class EmbeddingPersistRow:
    """Validated embedding vector ready for PostgreSQL persistence."""

    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    model_name: str
    dimensions: int
    config_version: str
    input_hash: str
    vector: tuple[float, ...]
    token_count: int | None


def format_pgvector_literal(values: tuple[float, ...] | list[float]) -> str:
    """Format a float vector as a safe pgvector text literal `[v1,v2,...]`."""
    return "[" + ",".join(f"{float(v):.8f}" for v in values) + "]"


def parse_pgvector_literal(raw: Any) -> tuple[float, ...]:
    """Parse a pgvector text or sequence representation into a float tuple."""
    if isinstance(raw, (list, tuple)):
        return tuple(float(x) for x in raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            inner = stripped[1:-1].strip()
            if not inner:
                return ()
            return tuple(float(part) for part in inner.split(","))
    raise ValueError(f"Unsupported pgvector value type: {type(raw).__name__}")


def create_embedding_job(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
    max_attempts: int,
) -> EmbeddingJob:
    """Create a queued embedding job, rejecting duplicate active jobs for the same space."""
    repo = session.scalar(
        select(Repository).where(Repository.id == repository_id).with_for_update()
    )
    if repo is None:
        raise NotFoundError(
            f"Repository '{repository_id}' was not found.",
            code="repository_not_found",
        )
    now = utcnow()
    total_chunks = int(
        session.scalar(select(func.count(CodeChunk.id)).where(CodeChunk.snapshot_id == snapshot_id))
        or 0
    )
    already_embedded = count_snapshot_embeddings(
        session,
        snapshot_id=snapshot_id,
        model_name=model_name,
        dimensions=dimensions,
        config_version=config_version,
    )
    job = EmbeddingJob(
        repository_id=repository_id,
        snapshot_id=snapshot_id,
        model_name=model_name,
        dimensions=dimensions,
        config_version=config_version,
        status="queued",
        current_stage="queued",
        attempt_count=0,
        max_attempts=max_attempts,
        cancel_requested=False,
        total_chunks=total_chunks,
        eligible_chunks=max(0, total_chunks - already_embedded),
        embedded_chunks=already_embedded,
        created_at=now,
        updated_at=now,
    )
    try:
        with session.begin_nested():
            session.add(job)
            session.flush()
    except IntegrityError as exc:
        active = session.scalar(
            select(EmbeddingJob)
            .where(
                EmbeddingJob.snapshot_id == snapshot_id,
                EmbeddingJob.model_name == model_name,
                EmbeddingJob.dimensions == dimensions,
                EmbeddingJob.config_version == config_version,
                EmbeddingJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        details: dict[str, object] = {
            "snapshot_id": str(snapshot_id),
            "model_name": model_name,
            "dimensions": dimensions,
        }
        if active is not None:
            details["active_job_id"] = str(active.id)
            details["active_status"] = active.status
        raise ConflictError(
            "An embedding job is already queued or running for this snapshot and model.",
            code="embedding_already_active",
            details=details,
        ) from exc

    upsert_snapshot_embedding_state(
        session,
        repository_id=repository_id,
        snapshot_id=snapshot_id,
        model_name=model_name,
        dimensions=dimensions,
        config_version=config_version,
        status="in_progress",
        total_chunks=total_chunks,
        embedded_chunks=already_embedded,
        last_job_id=job.id,
        last_error_code=None,
        last_error_message=None,
    )
    return job


def get_embedding_job(session: Session, job_id: uuid.UUID) -> EmbeddingJob | None:
    """Fetch an embedding job by ID."""
    return session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id))


def get_latest_embedding_job_for_snapshot(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
) -> EmbeddingJob | None:
    """Return the latest embedding job for a snapshot and embedding space."""
    return session.scalar(
        select(EmbeddingJob)
        .where(
            EmbeddingJob.snapshot_id == snapshot_id,
            EmbeddingJob.model_name == model_name,
            EmbeddingJob.dimensions == dimensions,
            EmbeddingJob.config_version == config_version,
        )
        .order_by(desc(EmbeddingJob.created_at))
        .limit(1)
    )


def count_snapshot_embeddings(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
) -> int:
    """Count compatible embeddings persisted for a snapshot."""
    return int(
        session.scalar(
            select(func.count(ChunkEmbedding.id)).where(
                ChunkEmbedding.snapshot_id == snapshot_id,
                ChunkEmbedding.model_name == model_name,
                ChunkEmbedding.dimensions == dimensions,
                ChunkEmbedding.config_version == config_version,
            )
        )
        or 0
    )


def get_snapshot_embedding_state(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
) -> SnapshotEmbeddingState | None:
    """Fetch embedding readiness state for a snapshot and embedding space."""
    return session.scalar(
        select(SnapshotEmbeddingState).where(
            SnapshotEmbeddingState.snapshot_id == snapshot_id,
            SnapshotEmbeddingState.model_name == model_name,
            SnapshotEmbeddingState.dimensions == dimensions,
            SnapshotEmbeddingState.config_version == config_version,
        )
    )


def upsert_snapshot_embedding_state(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
    status: str,
    total_chunks: int,
    embedded_chunks: int,
    last_job_id: uuid.UUID | None = None,
    last_error_code: str | None = None,
    last_error_message: str | None = None,
    ready_at: datetime | None = None,
) -> SnapshotEmbeddingState:
    """Create or update snapshot embedding readiness metadata without modifying snapshots."""
    now = utcnow()
    existing = get_snapshot_embedding_state(
        session,
        snapshot_id=snapshot_id,
        model_name=model_name,
        dimensions=dimensions,
        config_version=config_version,
    )
    if existing is None:
        state = SnapshotEmbeddingState(
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            model_name=model_name,
            dimensions=dimensions,
            config_version=config_version,
            status=status,
            total_chunks=total_chunks,
            embedded_chunks=embedded_chunks,
            last_job_id=last_job_id,
            last_error_code=last_error_code,
            last_error_message=last_error_message,
            ready_at=ready_at,
            updated_at=now,
        )
        session.add(state)
        session.flush()
        return state

    existing.status = status
    existing.total_chunks = total_chunks
    existing.embedded_chunks = embedded_chunks
    if last_job_id is not None:
        existing.last_job_id = last_job_id
    existing.last_error_code = last_error_code
    existing.last_error_message = last_error_message
    if ready_at is not None:
        existing.ready_at = ready_at
    existing.updated_at = now
    session.flush()
    return existing


def claim_embedding_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    worker_id: str,
) -> EmbeddingJob | None:
    """Atomically claim a queued embedding job with attempt-token fencing."""
    now = utcnow()
    job = session.scalar(
        select(EmbeddingJob)
        .where(
            EmbeddingJob.id == job_id,
            EmbeddingJob.status == "queued",
            or_(EmbeddingJob.next_retry_at.is_(None), EmbeddingJob.next_retry_at <= now),
        )
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return None

    if job.cancel_requested:
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.completed_at = now
        job.updated_at = now
        session.flush()
        return None

    job.status = "running"
    job.current_stage = "preparing"
    job.worker_id = worker_id
    job.attempt_token = uuid.uuid4()
    job.attempt_count += 1
    if job.started_at is None:
        job.started_at = now
    job.heartbeat_at = now
    job.next_retry_at = None
    job.error_code = None
    job.error_message = None
    job.retryable = False
    job.updated_at = now
    session.flush()
    return job


def reserve_embedding_provider_request(
    session: Session, *, job_id: uuid.UUID, attempt_token: uuid.UUID, max_requests: int
) -> int:
    """Reserve one attempt durably before transport, even if it fails or is retried."""
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError("Embedding request reservation rejected: stale attempt.")
    if job.cancel_requested:
        raise ConflictError("Embedding job cancelled.", code="embedding_job_cancelled")
    if job.provider_requests >= max_requests:
        raise BudgetExceededError(
            "Embedding job exhausted its provider request budget (including retries).",
            code="embedding_request_budget_exceeded",
        )
    job.provider_requests += 1
    job.updated_at = utcnow()
    session.flush()
    return job.provider_requests


def update_embedding_job_progress(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    current_stage: str | None = None,
    total_chunks: int | None = None,
    eligible_chunks: int | None = None,
    embedded_chunks: int | None = None,
    unique_inputs: int | None = None,
    cache_hits: int | None = None,
    provider_requests: int | None = None,
    total_tokens: int | None = None,
    estimated_cost_usd: float | None = None,
) -> bool:
    """Update embedding job progress and heartbeat for the owning attempt."""
    now = utcnow()
    values: dict[str, Any] = {
        "heartbeat_at": now,
        "updated_at": now,
    }
    if current_stage is not None:
        values["current_stage"] = current_stage
    if total_chunks is not None:
        values["total_chunks"] = total_chunks
    if eligible_chunks is not None:
        values["eligible_chunks"] = eligible_chunks
    if embedded_chunks is not None:
        values["embedded_chunks"] = embedded_chunks
    if unique_inputs is not None:
        values["unique_inputs"] = unique_inputs
    if cache_hits is not None:
        values["cache_hits"] = cache_hits
    if provider_requests is not None:
        values["provider_requests"] = provider_requests
    if total_tokens is not None:
        values["total_tokens"] = total_tokens
    if estimated_cost_usd is not None:
        values["estimated_cost_usd"] = estimated_cost_usd

    cancel_flag = session.execute(
        update(EmbeddingJob)
        .where(
            EmbeddingJob.id == job_id,
            EmbeddingJob.status == "running",
            EmbeddingJob.attempt_token == attempt_token,
        )
        .values(**values)
        .returning(EmbeddingJob.cancel_requested)
    ).scalar_one_or_none()
    if cancel_flag is None:
        raise StaleAttemptError(
            f"Embedding progress update rejected: attempt token for job '{job_id}' is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    return bool(cancel_flag)


def heartbeat_embedding_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
) -> bool:
    """Refresh embedding job heartbeat for the owning attempt."""
    return update_embedding_job_progress(
        session,
        job_id=job_id,
        attempt_token=attempt_token,
    )


def request_embedding_job_cancellation(
    session: Session,
    *,
    job_id: uuid.UUID,
) -> EmbeddingJob:
    """Request cooperative cancellation of a queued or running embedding job."""
    now = utcnow()
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if job is None:
        raise NotFoundError(f"Embedding job '{job_id}' was not found.", code="job_not_found")
    if job.status in {"completed", "failed", "cancelled"}:
        raise ConflictError(
            f"Embedding job '{job_id}' is already in terminal state '{job.status}'.",
            code="job_already_terminal",
            details={"status": job.status},
        )
    job.cancel_requested = True
    job.updated_at = now
    if job.status == "queued":
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.completed_at = now
        embedded = count_snapshot_embeddings(
            session,
            snapshot_id=job.snapshot_id,
            model_name=job.model_name,
            dimensions=job.dimensions,
            config_version=job.config_version,
        )
        upsert_snapshot_embedding_state(
            session,
            repository_id=job.repository_id,
            snapshot_id=job.snapshot_id,
            model_name=job.model_name,
            dimensions=job.dimensions,
            config_version=job.config_version,
            status="partial" if embedded > 0 else "not_started",
            total_chunks=job.total_chunks,
            embedded_chunks=embedded,
            last_job_id=job.id,
        )
    session.flush()
    return job


def list_unembedded_chunks_for_snapshot(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    repository_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    config_version: str,
) -> tuple[int, list[ChunkForEmbedding]]:
    """Return `(total_chunks, missing_chunks)` for resumable embedding execution."""
    total_chunks = int(
        session.scalar(select(func.count(CodeChunk.id)).where(CodeChunk.snapshot_id == snapshot_id))
        or 0
    )
    existing_subq = (
        select(ChunkEmbedding.chunk_id)
        .where(
            ChunkEmbedding.snapshot_id == snapshot_id,
            ChunkEmbedding.model_name == model_name,
            ChunkEmbedding.dimensions == dimensions,
            ChunkEmbedding.config_version == config_version,
        )
        .subquery()
    )
    rows = session.execute(
        select(
            CodeChunk.id,
            CodeChunk.snapshot_id,
            IndexedFile.path,
            IndexedFile.language,
            CodeChunk.chunk_type,
            CodeChunk.qualified_name,
            CodeChunk.start_line,
            CodeChunk.end_line,
            CodeChunk.source_text,
        )
        .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
        .where(
            CodeChunk.snapshot_id == snapshot_id,
            CodeChunk.id.notin_(select(existing_subq.c.chunk_id)),
        )
        .order_by(asc(IndexedFile.path), asc(CodeChunk.chunk_index))
    ).all()
    missing = [
        ChunkForEmbedding(
            chunk_id=row[0],
            snapshot_id=row[1],
            repository_id=repository_id,
            file_path=str(row[2]),
            language=str(row[3]),
            chunk_type=str(row[4]),
            qualified_name=str(row[5]) if row[5] is not None else None,
            start_line=int(row[6]),
            end_line=int(row[7]),
            source_text=str(row[8]),
        )
        for row in rows
    ]
    return total_chunks, missing


def lookup_cached_embeddings_by_hash(
    session: Session,
    *,
    input_hashes: list[str],
    model_name: str,
    dimensions: int,
    config_version: str,
) -> dict[str, tuple[tuple[float, ...], int | None]]:
    """Fetch existing compatible embedding vectors by exact cache input_hash."""
    if not input_hashes:
        return {}
    cached: dict[str, tuple[tuple[float, ...], int | None]] = {}
    unique_hashes = list(dict.fromkeys(input_hashes))
    for idx in range(0, len(unique_hashes), 500):
        batch = unique_hashes[idx : idx + 500]
        rows = session.execute(
            select(
                ChunkEmbedding.input_hash,
                ChunkEmbedding.embedding,
                ChunkEmbedding.token_count,
            ).where(
                ChunkEmbedding.input_hash.in_(batch),
                ChunkEmbedding.model_name == model_name,
                ChunkEmbedding.dimensions == dimensions,
                ChunkEmbedding.config_version == config_version,
            )
        ).all()
        for input_hash, raw_vec, tok in rows:
            key = str(input_hash)
            if key in cached:
                continue
            try:
                vec = parse_pgvector_literal(raw_vec)
            except ValueError:
                continue
            if len(vec) == dimensions:
                token_val = int(tok) if isinstance(tok, (int, float)) else None
                cached[key] = (vec, token_val)
    return cached


def find_existing_cached_hashes(
    session: Session,
    *,
    input_hashes: list[str],
    model_name: str,
    dimensions: int,
    config_version: str,
) -> set[str]:
    """Return subset of input_hashes that already have compatible persisted embeddings."""
    if not input_hashes:
        return set()
    found: set[str] = set()
    unique_hashes = list(dict.fromkeys(input_hashes))
    for idx in range(0, len(unique_hashes), 500):
        batch = unique_hashes[idx : idx + 500]
        rows = session.scalars(
            select(ChunkEmbedding.input_hash)
            .where(
                ChunkEmbedding.input_hash.in_(batch),
                ChunkEmbedding.model_name == model_name,
                ChunkEmbedding.dimensions == dimensions,
                ChunkEmbedding.config_version == config_version,
            )
            .distinct()
        )
        for h in rows:
            found.add(str(h))
    return found


def persist_chunk_embeddings_batch(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    rows: list[EmbeddingPersistRow],
) -> int:
    """Persist a batch of verified embeddings idempotently under attempt fencing."""
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Embedding batch write rejected: attempt token for job '{job_id}' is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    if job.cancel_requested:
        raise ConflictError(
            f"Embedding batch write aborted: job '{job_id}' was cancelled.",
            code="job_cancelled",
            details={"job_id": str(job_id)},
        )

    if not rows:
        return 0

    now = utcnow()
    payload: list[dict[str, object]] = []
    for r in rows:
        if len(r.vector) != r.dimensions:
            raise ValueError(
                f"Vector dimension mismatch: expected {r.dimensions}, got {len(r.vector)}"
            )
        payload.append(
            {
                "id": uuid.uuid4(),
                "chunk_id": r.chunk_id,
                "snapshot_id": r.snapshot_id,
                "repository_id": r.repository_id,
                "model_name": r.model_name,
                "dimensions": r.dimensions,
                "config_version": r.config_version,
                "input_hash": r.input_hash,
                "embedding": format_pgvector_literal(r.vector),
                "token_count": r.token_count,
                "created_at": now,
            }
        )

    result = session.execute(
        text(
            """
            INSERT INTO chunk_embeddings (
                id, chunk_id, snapshot_id, repository_id,
                model_name, dimensions, config_version, input_hash,
                embedding, token_count, created_at
            ) VALUES (
                :id, :chunk_id, :snapshot_id, :repository_id,
                :model_name, :dimensions, :config_version, :input_hash,
                CAST(:embedding AS vector), :token_count, :created_at
            )
            ON CONFLICT ON CONSTRAINT uq_chunk_embeddings_space DO UPDATE
            SET input_hash = EXCLUDED.input_hash,
                embedding = EXCLUDED.embedding,
                token_count = EXCLUDED.token_count,
                created_at = EXCLUDED.created_at
            WHERE chunk_embeddings.input_hash IS DISTINCT FROM EXCLUDED.input_hash
            """
        ),
        payload,
    )
    inserted = int(result.rowcount or 0) if isinstance(result, CursorResult) else 0

    total_embedded = count_snapshot_embeddings(
        session,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
    )
    job.embedded_chunks = total_embedded
    job.heartbeat_at = now
    job.updated_at = now
    session.flush()
    return inserted


def mark_embedding_job_completed(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    total_chunks: int,
    eligible_chunks: int,
    unique_inputs: int,
    cache_hits: int,
    provider_requests: int,
    total_tokens: int,
    estimated_cost_usd: float,
) -> None:
    """Finalize an embedding job and mark snapshot embedding state ready."""
    now = utcnow()
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if (
        job is None
        or job.status != "running"
        or job.attempt_token != attempt_token
        or job.cancel_requested
    ):
        raise StaleAttemptError(
            f"Embedding completion rejected: job '{job_id}' ownership was lost or cancelled.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )

    embedded_count = count_snapshot_embeddings(
        session,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
    )
    job.status = "completed"
    job.current_stage = "completed"
    job.total_chunks = total_chunks
    job.eligible_chunks = eligible_chunks
    job.embedded_chunks = embedded_count
    job.unique_inputs = unique_inputs
    job.cache_hits = cache_hits
    job.provider_requests = provider_requests
    job.total_tokens = total_tokens
    job.estimated_cost_usd = estimated_cost_usd
    job.attempt_token = None
    job.worker_id = None
    job.heartbeat_at = now
    job.completed_at = now
    job.updated_at = now
    job.error_code = None
    job.error_message = None
    job.retryable = False
    session.flush()

    upsert_snapshot_embedding_state(
        session,
        repository_id=job.repository_id,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
        status="ready" if embedded_count >= total_chunks else "partial",
        total_chunks=total_chunks,
        embedded_chunks=embedded_count,
        last_job_id=job.id,
        last_error_code=None,
        last_error_message=None,
        ready_at=now if embedded_count >= total_chunks else None,
    )


def mark_embedding_job_failed_or_retry(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    error_code: str,
    error_message: str,
    retryable: bool,
    backoff_base_seconds: float,
) -> str:
    """Record embedding job retry or terminal failure without affecting the Phase 2 snapshot."""
    now = utcnow()
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Embedding failure transition rejected: attempt token for job '{job_id}' is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )

    embedded_count = count_snapshot_embeddings(
        session,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
    )

    if job.cancel_requested:
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.embedded_chunks = embedded_count
        job.completed_at = now
        job.attempt_token = None
        job.worker_id = None
        job.heartbeat_at = None
        job.updated_at = now
        session.flush()
        upsert_snapshot_embedding_state(
            session,
            repository_id=job.repository_id,
            snapshot_id=job.snapshot_id,
            model_name=job.model_name,
            dimensions=job.dimensions,
            config_version=job.config_version,
            status="partial" if embedded_count > 0 else "not_started",
            total_chunks=job.total_chunks,
            embedded_chunks=embedded_count,
            last_job_id=job.id,
        )
        return "cancelled"

    if retryable and job.attempt_count < job.max_attempts:
        delay_seconds = backoff_base_seconds * (2 ** max(0, job.attempt_count - 1))
        job.status = "queued"
        job.current_stage = "queued"
        job.embedded_chunks = embedded_count
        job.attempt_token = None
        job.worker_id = None
        job.heartbeat_at = None
        job.next_retry_at = now + timedelta(seconds=delay_seconds)
        job.error_code = error_code
        job.error_message = error_message[:1000]
        job.retryable = True
        job.updated_at = now
        session.flush()
        return "queued"

    job.status = "failed"
    job.current_stage = "failed"
    job.embedded_chunks = embedded_count
    job.attempt_token = None
    job.worker_id = None
    job.heartbeat_at = None
    job.next_retry_at = None
    job.error_code = error_code
    job.error_message = error_message[:1000]
    job.retryable = retryable
    job.completed_at = now
    job.updated_at = now
    session.flush()

    upsert_snapshot_embedding_state(
        session,
        repository_id=job.repository_id,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
        status="partial" if embedded_count > 0 else "failed",
        total_chunks=job.total_chunks,
        embedded_chunks=embedded_count,
        last_job_id=job.id,
        last_error_code=error_code,
        last_error_message=error_message[:1000],
    )
    return "failed"


def mark_embedding_job_cancelled(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
) -> None:
    """Finalize a cooperatively cancelled embedding job under attempt fencing."""
    now = utcnow()
    job = session.scalar(select(EmbeddingJob).where(EmbeddingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Embedding cancellation rejected: attempt token for job '{job_id}' is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    embedded_count = count_snapshot_embeddings(
        session,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
    )
    job.status = "cancelled"
    job.current_stage = "cancelled"
    job.embedded_chunks = embedded_count
    job.attempt_token = None
    job.worker_id = None
    job.heartbeat_at = None
    job.completed_at = now
    job.updated_at = now
    session.flush()
    upsert_snapshot_embedding_state(
        session,
        repository_id=job.repository_id,
        snapshot_id=job.snapshot_id,
        model_name=job.model_name,
        dimensions=job.dimensions,
        config_version=job.config_version,
        status="partial" if embedded_count > 0 else "not_started",
        total_chunks=job.total_chunks,
        embedded_chunks=embedded_count,
        last_job_id=job.id,
    )


def recover_stale_embedding_jobs(
    session: Session,
    *,
    stale_before: datetime,
    backoff_base_seconds: float,
) -> list[tuple[uuid.UUID, str]]:
    """Recover running embedding jobs whose worker heartbeat expired."""
    now = utcnow()
    stale_jobs = list(
        session.scalars(
            select(EmbeddingJob)
            .where(
                EmbeddingJob.status == "running",
                EmbeddingJob.heartbeat_at.is_not(None),
                EmbeddingJob.heartbeat_at < stale_before,
            )
            .with_for_update(skip_locked=True)
        )
    )
    outcomes: list[tuple[uuid.UUID, str]] = []
    for job in stale_jobs:
        embedded_count = count_snapshot_embeddings(
            session,
            snapshot_id=job.snapshot_id,
            model_name=job.model_name,
            dimensions=job.dimensions,
            config_version=job.config_version,
        )
        job.embedded_chunks = embedded_count
        if job.cancel_requested:
            job.status = "cancelled"
            job.current_stage = "cancelled"
            job.completed_at = now
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.updated_at = now
            outcomes.append((job.id, "cancelled"))
            upsert_snapshot_embedding_state(
                session,
                repository_id=job.repository_id,
                snapshot_id=job.snapshot_id,
                model_name=job.model_name,
                dimensions=job.dimensions,
                config_version=job.config_version,
                status="partial" if embedded_count > 0 else "not_started",
                total_chunks=job.total_chunks,
                embedded_chunks=embedded_count,
                last_job_id=job.id,
            )
            continue

        if job.attempt_count < job.max_attempts:
            delay_seconds = backoff_base_seconds * (2 ** max(0, job.attempt_count - 1))
            job.status = "queued"
            job.current_stage = "queued"
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.next_retry_at = now + timedelta(seconds=delay_seconds)
            job.error_code = "worker_stale_timeout"
            job.error_message = "Worker heartbeat expired; embedding job rescheduled for retry."
            job.retryable = True
            job.updated_at = now
            outcomes.append((job.id, "queued"))
        else:
            job.status = "failed"
            job.current_stage = "failed"
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.completed_at = now
            job.error_code = "worker_stale_timeout"
            job.error_message = (
                "Worker heartbeat expired and maximum embedding retry attempts were exhausted."
            )
            job.retryable = False
            job.updated_at = now
            outcomes.append((job.id, "failed"))
            upsert_snapshot_embedding_state(
                session,
                repository_id=job.repository_id,
                snapshot_id=job.snapshot_id,
                model_name=job.model_name,
                dimensions=job.dimensions,
                config_version=job.config_version,
                status="partial" if embedded_count > 0 else "failed",
                total_chunks=job.total_chunks,
                embedded_chunks=embedded_count,
                last_job_id=job.id,
                last_error_code=job.error_code,
                last_error_message=job.error_message,
            )

    session.flush()
    return outcomes


def list_due_queued_embedding_jobs(
    session: Session,
    *,
    now: datetime,
    stale_queued_before: datetime,
    limit: int = 50,
) -> list[uuid.UUID]:
    """Return queued embedding job IDs ready for Redis dispatch reconciliation."""
    stmt = (
        select(EmbeddingJob.id)
        .where(
            EmbeddingJob.status == "queued",
            or_(
                EmbeddingJob.next_retry_at <= now,
                (
                    EmbeddingJob.next_retry_at.is_(None)
                    & (EmbeddingJob.updated_at <= stale_queued_before)
                ),
            ),
        )
        .order_by(asc(EmbeddingJob.created_at))
        .limit(limit)
    )
    return list(session.scalars(stmt))
