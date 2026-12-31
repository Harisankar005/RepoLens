"""Typed persistence operations for repositories, snapshots, AST entities, and jobs."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import asc, desc, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from repolens_api.core.exceptions import ConflictError, NotFoundError, StaleAttemptError
from repolens_api.db.base import utcnow
from repolens_api.db.models import (
    CodeChunk,
    EmbeddingJob,
    GraphEdge,
    GraphNode,
    IndexedFile,
    IndexingJob,
    Repository,
    Snapshot,
    SnapshotRetentionPin,
    Symbol,
)
from repolens_api.graph.models import GraphEdgePersistInput, GraphNodePersistInput
from repolens_api.indexing.lexical import build_chunk_lexical_text


@dataclass(frozen=True, slots=True)
class LanguageStat:
    """Aggregated file and byte counts for a single language in a snapshot."""

    language: str
    file_count: int
    line_count: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class FilePersistInput:
    """Prepared indexed file record ready for transactional persistence."""

    path: str
    language: str
    size_bytes: int
    content_sha256: str
    line_count: int
    parse_status: str
    parse_error: str | None
    dependency_hints_json: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class BaseSnapshotFileData:
    """Persisted file, chunks, and symbols loaded from a base snapshot for incremental reuse."""

    file: IndexedFile
    chunks: list[CodeChunk]
    symbols: list[Symbol]


@dataclass(frozen=True, slots=True)
class SnapshotRetentionCleanupResult:
    """Summary of snapshot retention pruning with active-snapshot protection."""

    deleted_snapshot_ids: list[uuid.UUID]
    preserved_snapshot_ids: list[uuid.UUID]
    deleted_count: int
    preserved_count: int


@dataclass(frozen=True, slots=True)
class ChunkPersistInput:
    """Prepared AST or fallback chunk record ready for transactional persistence."""

    file_path: str
    chunk_uid: str
    chunk_index: int
    source_text: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    content_sha256: str
    char_count: int
    metadata_json: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SymbolPersistInput:
    """Prepared symbol declaration record ready for transactional persistence."""

    file_path: str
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
    metadata_json: dict[str, Any]


def upsert_repository(
    session: Session,
    *,
    canonical_url: str,
    owner: str,
    name: str,
) -> Repository:
    """Return an existing canonical repository or create a new record safely."""
    existing = session.scalar(select(Repository).where(Repository.canonical_url == canonical_url))
    if existing is not None:
        return existing

    repo = Repository(
        canonical_url=canonical_url,
        owner=owner,
        name=name,
    )
    try:
        with session.begin_nested():
            session.add(repo)
            session.flush()
        return repo
    except IntegrityError:
        existing = session.scalar(
            select(Repository).where(Repository.canonical_url == canonical_url)
        )
        if existing is None:
            raise
        return existing


def _lock_repository_for_update(
    session: Session,
    repository_id: uuid.UUID,
    *,
    skip_locked: bool = False,
) -> Repository | None:
    """Acquire row lock on Repository first to enforce canonical lock ordering."""
    return session.scalar(
        select(Repository)
        .where(Repository.id == repository_id)
        .with_for_update(skip_locked=skip_locked)
    )


def create_indexing_job(
    session: Session,
    *,
    repository_id: uuid.UUID,
    requested_ref: str | None,
    max_attempts: int,
    indexing_mode: str = "auto",
    trigger_source: str = "manual",
    target_commit_sha: str | None = None,
    webhook_delivery_id: uuid.UUID | None = None,
) -> IndexingJob:
    """Create a queued indexing job, rejecting duplicate active jobs for the repository."""
    repo = _lock_repository_for_update(session, repository_id)
    if repo is None:
        raise NotFoundError(
            f"Repository '{repository_id}' was not found.",
            code="repository_not_found",
        )

    active = session.scalar(
        select(IndexingJob)
        .where(
            IndexingJob.repository_id == repository_id,
            IndexingJob.status.in_(["queued", "running"]),
        )
        .order_by(asc(IndexingJob.created_at), asc(IndexingJob.id))
        .with_for_update()
        .limit(1)
    )
    if active is not None:
        raise ConflictError(
            "An indexing job is already queued or running for this repository.",
            code="indexing_already_active",
            details={
                "repository_id": str(repository_id),
                "active_job_id": str(active.id),
                "active_status": active.status,
            },
        )

    now = utcnow()
    job = IndexingJob(
        repository_id=repository_id,
        requested_ref=requested_ref,
        target_commit_sha=target_commit_sha,
        indexing_mode=indexing_mode,
        trigger_source=trigger_source,
        webhook_delivery_id=webhook_delivery_id,
        status="queued",
        current_stage="queued",
        attempt_count=0,
        max_attempts=max_attempts,
        cancel_requested=False,
        created_at=now,
        updated_at=now,
    )
    try:
        with session.begin_nested():
            session.add(job)
            repo.updated_at = now
            session.flush()
        return job
    except IntegrityError as exc:
        active_retry = session.scalar(
            select(IndexingJob)
            .where(
                IndexingJob.repository_id == repository_id,
                IndexingJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        details: dict[str, object] = {"repository_id": str(repository_id)}
        if active_retry is not None:
            details["active_job_id"] = str(active_retry.id)
            details["active_status"] = active_retry.status
        raise ConflictError(
            "An indexing job is already queued or running for this repository.",
            code="indexing_already_active",
            details=details,
        ) from exc


def get_job(session: Session, job_id: uuid.UUID) -> IndexingJob | None:
    """Fetch an indexing job by ID."""
    return session.scalar(
        select(IndexingJob)
        .options(joinedload(IndexingJob.repository), joinedload(IndexingJob.snapshot))
        .where(IndexingJob.id == job_id)
    )


def get_repository(session: Session, repo_id: uuid.UUID) -> Repository | None:
    """Fetch a repository with its latest completed snapshot."""
    return session.scalar(
        select(Repository)
        .options(joinedload(Repository.latest_snapshot))
        .where(Repository.id == repo_id)
    )


def get_latest_job_for_repository(
    session: Session,
    repository_id: uuid.UUID,
) -> IndexingJob | None:
    """Return the most recently created indexing job for a repository."""
    return session.scalar(
        select(IndexingJob)
        .where(IndexingJob.repository_id == repository_id)
        .order_by(desc(IndexingJob.created_at), desc(IndexingJob.id))
        .limit(1)
    )


def get_latest_jobs_for_repositories(
    session: Session, repository_ids: list[uuid.UUID]
) -> dict[uuid.UUID, IndexingJob]:
    """Fetch the latest job per repository with a single PostgreSQL DISTINCT ON query."""
    if not repository_ids:
        return {}
    jobs = session.scalars(
        select(IndexingJob)
        .where(IndexingJob.repository_id.in_(repository_ids))
        .distinct(IndexingJob.repository_id)
        .order_by(IndexingJob.repository_id, desc(IndexingJob.created_at), desc(IndexingJob.id))
    )
    return {job.repository_id: job for job in jobs}


def get_queued_job_for_repository(
    session: Session,
    repository_id: uuid.UUID,
) -> IndexingJob | None:
    """Return the single queued indexing job for a repository, if one exists."""
    return session.scalar(
        select(IndexingJob)
        .where(
            IndexingJob.repository_id == repository_id,
            IndexingJob.status == "queued",
        )
        .limit(1)
    )


def claim_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    worker_id: str,
) -> IndexingJob | None:
    """Atomically claim a queued job for execution if ready and not cancelled."""
    repo_id = session.scalar(select(IndexingJob.repository_id).where(IndexingJob.id == job_id))
    if repo_id is None:
        return None
    if _lock_repository_for_update(session, repo_id) is None:
        return None

    now = utcnow()
    job = session.scalar(
        select(IndexingJob)
        .where(
            IndexingJob.id == job_id,
            IndexingJob.status == "queued",
            or_(IndexingJob.next_retry_at.is_(None), IndexingJob.next_retry_at <= now),
        )
        .with_for_update()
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

    # Serialize concurrent execution per repository: wait if another job for this repo is running.
    other_running = session.scalar(
        select(IndexingJob.id)
        .where(
            IndexingJob.repository_id == job.repository_id,
            IndexingJob.status == "running",
            IndexingJob.id != job.id,
        )
        .with_for_update()
        .limit(1)
    )
    if other_running is not None:
        job.next_retry_at = now + timedelta(seconds=2)
        job.updated_at = now
        session.flush()
        return None

    job.status = "running"
    job.current_stage = "validating"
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


def update_job_progress(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    current_stage: str | None = None,
    resolved_commit_sha: str | None = None,
    discovered_files: int | None = None,
    processed_files: int | None = None,
    produced_chunks: int | None = None,
    extracted_symbols: int | None = None,
    snapshot_id: uuid.UUID | None = None,
    indexing_mode: str | None = None,
    base_snapshot_id: uuid.UUID | None = None,
    base_commit_sha: str | None = None,
    reused_files: int | None = None,
    reparsed_files: int | None = None,
    reused_chunks: int | None = None,
    recomputed_chunks: int | None = None,
    reused_embeddings: int | None = None,
    fallback_reason: str | None = None,
) -> bool:
    """Update job progress and heartbeat for the owning attempt; raise if fenced."""
    now = utcnow()
    values: dict[str, Any] = {
        "heartbeat_at": now,
        "updated_at": now,
    }
    if current_stage is not None:
        values["current_stage"] = current_stage
    if resolved_commit_sha is not None:
        values["resolved_commit_sha"] = resolved_commit_sha
    if discovered_files is not None:
        values["discovered_files"] = discovered_files
    if processed_files is not None:
        values["processed_files"] = processed_files
    if produced_chunks is not None:
        values["produced_chunks"] = produced_chunks
    if extracted_symbols is not None:
        values["extracted_symbols"] = extracted_symbols
    if snapshot_id is not None:
        values["snapshot_id"] = snapshot_id
    if indexing_mode is not None:
        values["indexing_mode"] = indexing_mode
    if base_snapshot_id is not None:
        values["base_snapshot_id"] = base_snapshot_id
    if base_commit_sha is not None:
        values["base_commit_sha"] = base_commit_sha
    if reused_files is not None:
        values["reused_files"] = reused_files
    if reparsed_files is not None:
        values["reparsed_files"] = reparsed_files
    if reused_chunks is not None:
        values["reused_chunks"] = reused_chunks
    if recomputed_chunks is not None:
        values["recomputed_chunks"] = recomputed_chunks
    if reused_embeddings is not None:
        values["reused_embeddings"] = reused_embeddings
    if fallback_reason is not None:
        values["fallback_reason"] = fallback_reason

    cancel_flag = session.execute(
        update(IndexingJob)
        .where(
            IndexingJob.id == job_id,
            IndexingJob.status == "running",
            IndexingJob.attempt_token == attempt_token,
        )
        .values(**values)
        .returning(IndexingJob.cancel_requested)
    ).scalar_one_or_none()
    if cancel_flag is None:
        raise StaleAttemptError(
            f"Progress update rejected: attempt token for job '{job_id}' is stale or inactive.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    return bool(cancel_flag)


def heartbeat_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
) -> bool:
    """Refresh job heartbeat for the owning attempt; raise StaleAttemptError if fenced."""
    return update_job_progress(session, job_id=job_id, attempt_token=attempt_token)


def request_job_cancellation(session: Session, *, job_id: uuid.UUID) -> IndexingJob:
    """Request cooperative cancellation (or cancel immediately if still queued)."""
    repo_id = session.scalar(select(IndexingJob.repository_id).where(IndexingJob.id == job_id))
    if repo_id is None:
        raise NotFoundError(f"Indexing job '{job_id}' was not found.", code="job_not_found")
    _lock_repository_for_update(session, repo_id)

    now = utcnow()
    job = session.scalar(select(IndexingJob).where(IndexingJob.id == job_id).with_for_update())
    if job is None:
        raise NotFoundError(f"Indexing job '{job_id}' was not found.", code="job_not_found")

    if job.status in {"completed", "failed", "cancelled"}:
        raise ConflictError(
            f"Indexing job '{job_id}' is already in terminal state '{job.status}'.",
            code="job_already_terminal",
            details={"status": job.status},
        )

    job.cancel_requested = True
    job.updated_at = now
    if job.status == "queued":
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.completed_at = now
    session.flush()
    return job


def mark_job_completed(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    snapshot_id: uuid.UUID,
    discovered_files: int,
    processed_files: int,
    produced_chunks: int,
    extracted_symbols: int,
    indexing_mode: str | None = None,
    base_snapshot_id: uuid.UUID | None = None,
    base_commit_sha: str | None = None,
    reused_files: int = 0,
    reparsed_files: int = 0,
    reused_chunks: int = 0,
    recomputed_chunks: int = 0,
    reused_embeddings: int = 0,
    fallback_reason: str | None = None,
    current_stage: str = "completed",
) -> None:
    """Transition an indexing job to completed after verifying attempt ownership."""
    now = utcnow()
    values: dict[str, Any] = {
        "status": "completed",
        "current_stage": current_stage,
        "snapshot_id": snapshot_id,
        "discovered_files": discovered_files,
        "processed_files": processed_files,
        "produced_chunks": produced_chunks,
        "extracted_symbols": extracted_symbols,
        "reused_files": reused_files,
        "reparsed_files": reparsed_files,
        "reused_chunks": reused_chunks,
        "recomputed_chunks": recomputed_chunks,
        "reused_embeddings": reused_embeddings,
        "attempt_token": None,
        "worker_id": None,
        "heartbeat_at": now,
        "completed_at": now,
        "updated_at": now,
        "error_code": None,
        "error_message": None,
        "retryable": False,
    }
    if indexing_mode is not None:
        values["indexing_mode"] = indexing_mode
    if base_snapshot_id is not None:
        values["base_snapshot_id"] = base_snapshot_id
    if base_commit_sha is not None:
        values["base_commit_sha"] = base_commit_sha
    if fallback_reason is not None:
        values["fallback_reason"] = fallback_reason

    updated_id = session.execute(
        update(IndexingJob)
        .where(
            IndexingJob.id == job_id,
            IndexingJob.status == "running",
            IndexingJob.attempt_token == attempt_token,
            IndexingJob.cancel_requested.is_(False),
        )
        .values(**values)
        .returning(IndexingJob.id)
    ).scalar_one_or_none()
    if updated_id is None:
        raise StaleAttemptError(
            f"Completion rejected: job '{job_id}' ownership was lost or cancelled.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )


def complete_no_change_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    base_snapshot_id: uuid.UUID,
    commit_sha: str,
    discovered_files: int,
    reused_chunks: int,
    extracted_symbols: int,
    reused_embeddings: int = 0,
    fallback_reason: str = "no_change_same_commit",
    statement_timeout_ms: int | None = None,
) -> Snapshot:
    """Complete a no-change update cleanly under attempt fencing without new snapshot rows."""
    if statement_timeout_ms is not None and statement_timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}"))

    repo_id = session.scalar(select(IndexingJob.repository_id).where(IndexingJob.id == job_id))
    if repo_id is None:
        raise StaleAttemptError(
            f"No-change completion rejected: job '{job_id}' no longer exists.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    _lock_repository_for_update(session, repo_id)

    job = session.scalar(select(IndexingJob).where(IndexingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"No-change completion rejected: job '{job_id}' attempt token is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    if job.cancel_requested:
        raise ConflictError(
            f"No-change completion aborted: cancellation was requested for job '{job_id}'.",
            code="job_cancelled",
            details={"job_id": str(job_id)},
        )

    base_snap = session.get(Snapshot, base_snapshot_id)
    if base_snap is None or base_snap.status != "completed":
        raise ConflictError(
            f"Base snapshot '{base_snapshot_id}' is unavailable for no-change completion.",
            code="base_snapshot_unavailable",
        )

    mark_job_completed(
        session,
        job_id=job_id,
        attempt_token=attempt_token,
        snapshot_id=base_snap.id,
        discovered_files=discovered_files,
        processed_files=discovered_files,
        produced_chunks=reused_chunks,
        extracted_symbols=extracted_symbols,
        indexing_mode="no_change",
        base_snapshot_id=base_snap.id,
        base_commit_sha=commit_sha,
        reused_files=discovered_files,
        reparsed_files=0,
        reused_chunks=reused_chunks,
        recomputed_chunks=0,
        reused_embeddings=reused_embeddings,
        fallback_reason=fallback_reason,
        current_stage="completed_no_change",
    )
    return base_snap


def _finalize_failed_or_retry_locked(
    session: Session,
    *,
    repo: Repository,
    job: IndexingJob,
    error_code: str,
    error_message: str,
    retryable: bool,
    backoff_base_seconds: float,
    now: datetime,
    clear_snapshot_on_retry: bool = False,
) -> str:
    """Resolve retry vs supersession/merge vs terminal failure under Repository+Job locks.

    Because `uq_indexing_jobs_queued_repo` allows at most one queued job per repository while
    another job is running, a retryable running job cannot move back to `queued` when a newer
    queued job already exists. Instead:
    - Compatible same-branch jobs are superseded by the newer queued job; if the failed job
      was an explicit `full` rebuild on that branch, the queued job is upgraded to `full`
      so the full-rebuild requirement is preserved.
    - Incompatible historical-ref jobs (targeting a different ref from the queued job) fail
      explicitly with `retry_blocked_by_queued_job` without corrupting the queued job's ref.
    """
    if job.cancel_requested:
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.completed_at = now
        job.attempt_token = None
        job.worker_id = None
        job.heartbeat_at = None
        job.updated_at = now
        return "cancelled"

    if retryable and job.attempt_count < job.max_attempts:
        queued_job = session.scalar(
            select(IndexingJob)
            .where(
                IndexingJob.repository_id == job.repository_id,
                IndexingJob.status == "queued",
                IndexingJob.id != job.id,
            )
            .with_for_update()
        )
        if queued_job is None:
            delay_seconds = backoff_base_seconds * (2 ** max(0, job.attempt_count - 1))
            job.status = "queued"
            job.current_stage = "queued"
            if clear_snapshot_on_retry:
                job.snapshot_id = None
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.next_retry_at = now + timedelta(seconds=delay_seconds)
            job.error_code = error_code
            job.error_message = error_message[:1000]
            job.retryable = True
            job.updated_at = now
            return "queued"

        job_ref = job.requested_ref or repo.default_branch
        queued_ref = queued_job.requested_ref or repo.default_branch
        same_ref = (job_ref == queued_ref) or (
            job.requested_ref is None and queued_job.trigger_source == "webhook"
        )
        if same_ref:
            if job.indexing_mode == "full" and queued_job.indexing_mode != "full":
                queued_job.indexing_mode = "full"
            queued_job.coalesced_count += 1
            queued_job.updated_at = now
            job.status = "failed"
            job.current_stage = "failed"
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.next_retry_at = None
            job.error_code = "superseded_by_queued_job"
            job.error_message = (
                f"Superseded by newer queued job '{queued_job.id}' after {error_code}: "
                f"{error_message}"
            )[:1000]
            job.retryable = False
            job.completed_at = now
            job.updated_at = now
            return "failed"

        job.status = "failed"
        job.current_stage = "failed"
        job.attempt_token = None
        job.worker_id = None
        job.heartbeat_at = None
        job.next_retry_at = None
        job.error_code = "retry_blocked_by_queued_job"
        job.error_message = (
            f"Retry blocked by queued job '{queued_job.id}' for ref '{queued_job.requested_ref}' "
            f"after {error_code}: {error_message}"
        )[:1000]
        job.retryable = False
        job.completed_at = now
        job.updated_at = now
        return "failed"

    job.status = "failed"
    job.current_stage = "failed"
    job.attempt_token = None
    job.worker_id = None
    job.heartbeat_at = None
    job.next_retry_at = None
    job.error_code = error_code
    job.error_message = error_message[:1000]
    job.retryable = retryable
    job.completed_at = now
    job.updated_at = now
    return "failed"


def mark_job_failed_or_retry(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    error_code: str,
    error_message: str,
    retryable: bool,
    backoff_base_seconds: float,
) -> str:
    """Mark a running job for retry, supersession, or failure only if attempt_token owns it."""
    repo_id = session.scalar(select(IndexingJob.repository_id).where(IndexingJob.id == job_id))
    if repo_id is None:
        raise StaleAttemptError(f"Indexing job '{job_id}' no longer exists.")
    repo = _lock_repository_for_update(session, repo_id)
    if repo is None:
        raise StaleAttemptError(f"Repository '{repo_id}' for job '{job_id}' no longer exists.")

    now = utcnow()
    job = session.scalar(select(IndexingJob).where(IndexingJob.id == job_id).with_for_update())
    if job is None:
        raise StaleAttemptError(f"Indexing job '{job_id}' no longer exists.")

    if job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Failure transition rejected: attempt token for job '{job_id}' is stale or inactive.",
            details={
                "job_id": str(job_id),
                "current_status": job.status,
                "attempt_token": str(attempt_token),
            },
        )

    outcome = _finalize_failed_or_retry_locked(
        session,
        repo=repo,
        job=job,
        error_code=error_code,
        error_message=error_message,
        retryable=retryable,
        backoff_base_seconds=backoff_base_seconds,
        now=now,
    )
    session.flush()
    return outcome


def mark_job_cancelled(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    snapshot_id: uuid.UUID | None = None,
) -> None:
    """Finalize a cooperatively cancelled job only if attempt_token still owns it."""
    repo_id = session.scalar(select(IndexingJob.repository_id).where(IndexingJob.id == job_id))
    if repo_id is None:
        raise StaleAttemptError(
            f"Cancellation finalization rejected: job '{job_id}' no longer exists.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    _lock_repository_for_update(session, repo_id)

    now = utcnow()
    job = session.scalar(select(IndexingJob).where(IndexingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Cancellation finalization rejected: attempt token for job '{job_id}' is stale.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )
    if snapshot_id is not None:
        session.execute(
            update(Snapshot)
            .where(Snapshot.id == snapshot_id, Snapshot.status == "indexing")
            .values(status="cancelled", completed_at=now)
        )
    job.status = "cancelled"
    job.current_stage = "cancelled"
    job.attempt_token = None
    job.worker_id = None
    job.heartbeat_at = None
    job.completed_at = now
    job.updated_at = now
    session.flush()


def recover_stale_jobs(
    session: Session,
    *,
    stale_before: datetime,
    backoff_base_seconds: float,
) -> list[tuple[uuid.UUID, str]]:
    """Recover running jobs whose worker heartbeat expired without violating queued uniqueness."""
    now = utcnow()
    candidates = session.execute(
        select(IndexingJob.id, IndexingJob.repository_id)
        .where(
            IndexingJob.status == "running",
            IndexingJob.heartbeat_at.is_not(None),
            IndexingJob.heartbeat_at < stale_before,
        )
        .order_by(asc(IndexingJob.repository_id), asc(IndexingJob.created_at), asc(IndexingJob.id))
    ).all()

    outcomes: list[tuple[uuid.UUID, str]] = []
    for candidate_job_id, candidate_repo_id in candidates:
        with session.begin_nested():
            repo = _lock_repository_for_update(session, candidate_repo_id, skip_locked=True)
            if repo is None:
                continue
            job = session.scalar(
                select(IndexingJob)
                .where(
                    IndexingJob.id == candidate_job_id,
                    IndexingJob.status == "running",
                    IndexingJob.heartbeat_at.is_not(None),
                    IndexingJob.heartbeat_at < stale_before,
                )
                .with_for_update()
            )
            if job is None:
                continue

            if job.snapshot_id is not None:
                session.execute(
                    update(Snapshot)
                    .where(Snapshot.id == job.snapshot_id, Snapshot.status == "indexing")
                    .values(status="failed", completed_at=now)
                )

            has_retries_left = job.attempt_count < job.max_attempts
            outcome = _finalize_failed_or_retry_locked(
                session,
                repo=repo,
                job=job,
                error_code="worker_stale_timeout",
                error_message=(
                    "Worker heartbeat expired; job rescheduled for retry."
                    if has_retries_left
                    else "Worker heartbeat expired and maximum retry attempts were exhausted."
                ),
                retryable=has_retries_left,
                backoff_base_seconds=backoff_base_seconds,
                now=now,
                clear_snapshot_on_retry=True,
            )
            session.flush()
            outcomes.append((job.id, outcome))

    return outcomes


def list_due_queued_jobs(
    session: Session,
    *,
    now: datetime,
    stale_queued_before: datetime,
    limit: int = 50,
) -> list[uuid.UUID]:
    """Return queued job IDs ready for Redis dispatch reconciliation."""
    stmt = (
        select(IndexingJob.id)
        .where(
            IndexingJob.status == "queued",
            or_(
                IndexingJob.next_retry_at <= now,
                (
                    IndexingJob.next_retry_at.is_(None)
                    & (IndexingJob.updated_at <= stale_queued_before)
                ),
            ),
        )
        .order_by(asc(IndexingJob.created_at))
        .limit(limit)
    )
    return list(session.scalars(stmt))


def publish_snapshot_atomically(
    session: Session,
    *,
    repository_id: uuid.UUID,
    commit_sha: str,
    branch_or_ref: str,
    parser_config_version: str,
    chunk_config: dict[str, Any],
    started_at: datetime,
    clone_duration_ms: float,
    parse_duration_ms: float,
    persist_started_at: float,
    skipped_file_count: int,
    failed_file_count: int,
    files: list[FilePersistInput],
    chunks: list[ChunkPersistInput],
    symbols: list[SymbolPersistInput],
    graph_nodes: list[GraphNodePersistInput] | None = None,
    graph_edges: list[GraphEdgePersistInput] | None = None,
    graph_cycle_count: int = 0,
    graph_cyclic_node_count: int = 0,
    graph_file_cycle_count: int = 0,
    graph_symbol_cycle_count: int = 0,
    graph_scc_computed: bool = True,
    parent_snapshot_id: uuid.UUID | None = None,
    indexing_mode: str = "full",
    fallback_reason: str | None = None,
    diff_summary_json: dict[str, Any] | None = None,
    graph_recompute_duration_ms: float | None = None,
) -> Snapshot:
    """Persist an indexed snapshot and promote it atomically as the repository's latest."""
    import time

    resolved_graph_nodes = graph_nodes or []
    resolved_graph_edges = graph_edges or []
    now = utcnow()
    total_source_bytes = sum(f.size_bytes for f in files)
    snapshot = Snapshot(
        repository_id=repository_id,
        parent_snapshot_id=parent_snapshot_id,
        commit_sha=commit_sha,
        branch_or_ref=branch_or_ref,
        status="indexing",
        indexing_mode=indexing_mode,
        fallback_reason=fallback_reason,
        diff_summary_json=diff_summary_json or {},
        parser_config_version=parser_config_version,
        chunk_config=chunk_config,
        file_count=len(files),
        skipped_file_count=skipped_file_count,
        failed_file_count=failed_file_count,
        chunk_count=len(chunks),
        symbol_count=len(symbols),
        graph_node_count=len(resolved_graph_nodes),
        graph_edge_count=len(resolved_graph_edges),
        graph_cycle_count=graph_cycle_count,
        graph_cyclic_node_count=graph_cyclic_node_count,
        graph_file_cycle_count=graph_file_cycle_count,
        graph_symbol_cycle_count=graph_symbol_cycle_count,
        graph_scc_computed=graph_scc_computed,
        total_source_bytes=total_source_bytes,
        clone_duration_ms=round(clone_duration_ms, 2),
        parse_duration_ms=round(parse_duration_ms, 2),
        graph_recompute_duration_ms=(
            round(graph_recompute_duration_ms, 2)
            if graph_recompute_duration_ms is not None
            else None
        ),
        started_at=started_at,
        created_at=now,
    )
    session.add(snapshot)
    session.flush()

    file_id_by_path: dict[str, uuid.UUID] = {}
    file_rows: list[IndexedFile] = []
    for f in files:
        fid = uuid.uuid4()
        file_id_by_path[f.path] = fid
        file_rows.append(
            IndexedFile(
                id=fid,
                snapshot_id=snapshot.id,
                path=f.path,
                language=f.language,
                size_bytes=f.size_bytes,
                content_sha256=f.content_sha256,
                line_count=f.line_count,
                parse_status=f.parse_status,
                parse_error=f.parse_error,
                dependency_hints_json=f.dependency_hints_json,
                created_at=now,
            )
        )
    if file_rows:
        session.add_all(file_rows)
        session.flush()

    chunk_rows: list[CodeChunk] = [
        CodeChunk(
            id=uuid.uuid4(),
            snapshot_id=snapshot.id,
            file_id=file_id_by_path[c.file_path],
            chunk_uid=c.chunk_uid,
            chunk_index=c.chunk_index,
            source_text=c.source_text,
            lexical_text=build_chunk_lexical_text(
                file_path=c.file_path,
                qualified_name=c.qualified_name,
                chunk_type=c.chunk_type,
                source_text=c.source_text,
            ),
            chunk_type=c.chunk_type,
            qualified_name=c.qualified_name,
            start_line=c.start_line,
            end_line=c.end_line,
            start_byte=c.start_byte,
            end_byte=c.end_byte,
            content_sha256=c.content_sha256,
            char_count=c.char_count,
            metadata_json=c.metadata_json,
            created_at=now,
        )
        for c in chunks
    ]
    if chunk_rows:
        session.add_all(chunk_rows)
        session.flush()
        session.execute(
            text(
                """
                UPDATE code_chunks AS cc
                SET search_tsv =
                    setweight(
                        to_tsvector(
                            'simple',
                            coalesce(f.path, '') || ' ' || coalesce(cc.qualified_name, '')
                        ),
                        'A'
                    )
                    || setweight(
                        to_tsvector('simple', coalesce(cc.lexical_text, cc.source_text)),
                        'B'
                    )
                FROM files AS f
                WHERE cc.file_id = f.id
                  AND cc.snapshot_id = :snapshot_id
                """
            ),
            {"snapshot_id": snapshot.id},
        )

    symbol_id_by_key: dict[tuple[str, str], uuid.UUID] = {}
    symbol_rows: list[Symbol] = []
    for s in symbols:
        sid = uuid.uuid4()
        symbol_id_by_key[(s.file_path, s.qualified_name)] = sid
        symbol_rows.append(
            Symbol(
                id=sid,
                snapshot_id=snapshot.id,
                file_id=file_id_by_path[s.file_path],
                name=s.name,
                qualified_name=s.qualified_name,
                symbol_type=s.symbol_type,
                scope=s.scope,
                signature=s.signature,
                docstring=s.docstring,
                start_line=s.start_line,
                end_line=s.end_line,
                start_byte=s.start_byte,
                end_byte=s.end_byte,
                metadata_json=s.metadata_json,
                created_at=now,
            )
        )
    if symbol_rows:
        session.add_all(symbol_rows)
        session.flush()

    node_id_by_key: dict[str, uuid.UUID] = {}
    if resolved_graph_nodes:
        node_rows: list[GraphNode] = []
        for n in resolved_graph_nodes:
            nid = uuid.uuid5(snapshot.id, n.node_key)
            node_id_by_key[n.node_key] = nid
            node_fid = file_id_by_path.get(n.file_path) if n.file_path else None
            sid_val = (
                symbol_id_by_key.get((n.file_path, n.symbol_qualified_name))
                if n.file_path and n.symbol_qualified_name
                else None
            )
            node_rows.append(
                GraphNode(
                    id=nid,
                    snapshot_id=snapshot.id,
                    repository_id=repository_id,
                    node_key=n.node_key,
                    node_type=n.node_type,
                    label=n.label[:512],
                    qualified_name=n.qualified_name[:512] if n.qualified_name else None,
                    language=n.language,
                    file_id=node_fid,
                    symbol_id=sid_val,
                    file_path=n.file_path,
                    start_line=n.start_line,
                    end_line=n.end_line,
                    is_external=n.is_external,
                    is_unresolved=n.is_unresolved,
                    in_degree=n.in_degree,
                    out_degree=n.out_degree,
                    scc_id=n.scc_id,
                    metadata_json=n.metadata_json,
                    created_at=now,
                )
            )
        session.add_all(node_rows)
        session.flush()

    if resolved_graph_edges:
        edge_rows: list[GraphEdge] = []
        for e in resolved_graph_edges:
            src_nid = node_id_by_key.get(e.source_node_key)
            tgt_nid = node_id_by_key.get(e.target_node_key)
            if src_nid is None or tgt_nid is None:
                continue
            src_fid = file_id_by_path.get(e.source_file_path) if e.source_file_path else None
            tgt_fid = file_id_by_path.get(e.target_file_path) if e.target_file_path else None
            src_sid = (
                symbol_id_by_key.get((e.source_file_path, e.source_symbol_qualified_name))
                if e.source_file_path and e.source_symbol_qualified_name
                else None
            )
            tgt_sid = (
                symbol_id_by_key.get((e.target_file_path, e.target_symbol_qualified_name))
                if e.target_file_path and e.target_symbol_qualified_name
                else None
            )
            edge_rows.append(
                GraphEdge(
                    id=uuid.uuid5(snapshot.id, e.edge_uid),
                    snapshot_id=snapshot.id,
                    repository_id=repository_id,
                    edge_uid=e.edge_uid,
                    source_node_id=src_nid,
                    target_node_id=tgt_nid,
                    source_file_id=src_fid,
                    target_file_id=tgt_fid,
                    source_symbol_id=src_sid,
                    target_symbol_id=tgt_sid,
                    edge_type=e.edge_type,
                    target_kind=e.target_kind,
                    resolution_status=e.resolution_status,
                    confidence=e.confidence,
                    target_identifier=e.target_identifier[:512],
                    source_start_line=e.source_start_line,
                    source_end_line=e.source_end_line,
                    evidence_excerpt=e.evidence_excerpt,
                    metadata_json=e.metadata_json,
                    created_at=now,
                )
            )
        if edge_rows:
            session.add_all(edge_rows)

    session.flush()

    completed_now = utcnow()
    snapshot.persist_duration_ms = round((time.perf_counter() - persist_started_at) * 1000.0, 2)
    snapshot.status = "completed"
    snapshot.completed_at = completed_now

    repo = session.get(Repository, repository_id)
    if repo is not None:
        repo.latest_snapshot_id = snapshot.id
        if not repo.default_branch:
            repo.default_branch = branch_or_ref
        repo.updated_at = completed_now

    session.flush()
    return snapshot


def publish_snapshot_and_complete_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    repository_id: uuid.UUID,
    commit_sha: str,
    branch_or_ref: str,
    parser_config_version: str,
    chunk_config: dict[str, Any],
    started_at: datetime,
    clone_duration_ms: float,
    parse_duration_ms: float,
    persist_started_at: float,
    skipped_file_count: int,
    failed_file_count: int,
    files: list[FilePersistInput],
    chunks: list[ChunkPersistInput],
    symbols: list[SymbolPersistInput],
    graph_nodes: list[GraphNodePersistInput] | None = None,
    graph_edges: list[GraphEdgePersistInput] | None = None,
    graph_cycle_count: int = 0,
    graph_cyclic_node_count: int = 0,
    graph_file_cycle_count: int = 0,
    graph_symbol_cycle_count: int = 0,
    graph_scc_computed: bool = True,
    statement_timeout_ms: int | None = None,
    parent_snapshot_id: uuid.UUID | None = None,
    base_commit_sha: str | None = None,
    indexing_mode: str = "full",
    fallback_reason: str | None = None,
    diff_summary_json: dict[str, Any] | None = None,
    graph_recompute_duration_ms: float | None = None,
    reused_files: int = 0,
    reparsed_files: int | None = None,
    reused_chunks: int = 0,
    recomputed_chunks: int | None = None,
    reused_embeddings: int = 0,
) -> Snapshot:
    """Atomically verify job ownership & non-cancellation, publish snapshot, and complete job.

    Locks Repository then IndexingJob FOR UPDATE before creating any snapshot/file/chunk/symbol
    rows. If ownership was lost or cancellation was requested, no snapshot is published and the
    transaction is aborted cleanly.
    """
    if statement_timeout_ms is not None and statement_timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}"))

    _lock_repository_for_update(session, repository_id)
    job = session.scalar(select(IndexingJob).where(IndexingJob.id == job_id).with_for_update())
    if job is None or job.status != "running" or job.attempt_token != attempt_token:
        raise StaleAttemptError(
            f"Snapshot publication rejected: job '{job_id}' attempt token is stale.",
            details={
                "job_id": str(job_id),
                "current_status": job.status if job else None,
                "attempt_token": str(attempt_token),
            },
        )

    if job.cancel_requested:
        raise ConflictError(
            f"Snapshot publication aborted: cancellation was requested for job '{job_id}'.",
            code="job_cancelled",
            details={"job_id": str(job_id)},
        )

    snapshot = publish_snapshot_atomically(
        session,
        repository_id=repository_id,
        commit_sha=commit_sha,
        branch_or_ref=branch_or_ref,
        parser_config_version=parser_config_version,
        chunk_config=chunk_config,
        started_at=started_at,
        clone_duration_ms=clone_duration_ms,
        parse_duration_ms=parse_duration_ms,
        persist_started_at=persist_started_at,
        skipped_file_count=skipped_file_count,
        failed_file_count=failed_file_count,
        files=files,
        chunks=chunks,
        symbols=symbols,
        graph_nodes=graph_nodes,
        graph_edges=graph_edges,
        graph_cycle_count=graph_cycle_count,
        graph_cyclic_node_count=graph_cyclic_node_count,
        graph_file_cycle_count=graph_file_cycle_count,
        graph_symbol_cycle_count=graph_symbol_cycle_count,
        graph_scc_computed=graph_scc_computed,
        parent_snapshot_id=parent_snapshot_id,
        indexing_mode=indexing_mode,
        fallback_reason=fallback_reason,
        diff_summary_json=diff_summary_json,
        graph_recompute_duration_ms=graph_recompute_duration_ms,
    )
    resolved_reparsed = reparsed_files if reparsed_files is not None else len(files)
    resolved_recomputed = recomputed_chunks if recomputed_chunks is not None else len(chunks)
    mark_job_completed(
        session,
        job_id=job_id,
        attempt_token=attempt_token,
        snapshot_id=snapshot.id,
        discovered_files=len(files),
        processed_files=len(files),
        produced_chunks=len(chunks),
        extracted_symbols=len(symbols),
        indexing_mode=indexing_mode,
        base_snapshot_id=parent_snapshot_id,
        base_commit_sha=base_commit_sha,
        reused_files=reused_files,
        reparsed_files=resolved_reparsed,
        reused_chunks=reused_chunks,
        recomputed_chunks=resolved_recomputed,
        reused_embeddings=reused_embeddings,
        fallback_reason=fallback_reason,
        current_stage="completed_no_change" if indexing_mode == "no_change" else "completed",
    )
    return snapshot


def list_repositories(
    session: Session,
    *,
    limit: int = 20,
    offset: int = 0,
    search: str | None = None,
) -> tuple[list[Repository], int]:
    """Return paginated repositories ordered by most recently updated."""
    base_query = select(Repository)
    count_query = select(func.count(Repository.id))

    if search and search.strip():
        pattern = f"%{search.strip()}%"
        cond = or_(
            Repository.canonical_url.ilike(pattern),
            Repository.owner.ilike(pattern),
            Repository.name.ilike(pattern),
        )
        base_query = base_query.where(cond)
        count_query = count_query.where(cond)

    total = int(session.scalar(count_query) or 0)
    items = list(
        session.scalars(
            base_query.options(joinedload(Repository.latest_snapshot))
            .order_by(desc(Repository.updated_at), Repository.id)
            .limit(limit)
            .offset(offset)
        )
    )
    return items, total


def get_snapshot_language_distribution(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
) -> list[LanguageStat]:
    """Compute language distribution directly from persisted indexed files."""
    rows = session.execute(
        select(
            IndexedFile.language,
            func.count(IndexedFile.id),
            func.coalesce(func.sum(IndexedFile.line_count), 0),
            func.coalesce(func.sum(IndexedFile.size_bytes), 0),
        )
        .where(IndexedFile.snapshot_id == snapshot_id)
        .group_by(IndexedFile.language)
        .order_by(desc(func.count(IndexedFile.id)), asc(IndexedFile.language))
    ).all()
    return [
        LanguageStat(
            language=str(row[0]),
            file_count=int(row[1]),
            line_count=int(row[2]),
            total_bytes=int(row[3]),
        )
        for row in rows
    ]


def list_snapshot_files(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
    language: str | None = None,
    parse_status: str | None = None,
    path_prefix: str | None = None,
) -> tuple[list[IndexedFile], int]:
    """Return paginated indexed files for a snapshot with optional filters."""
    base_query = select(IndexedFile).where(IndexedFile.snapshot_id == snapshot_id)
    count_query = select(func.count(IndexedFile.id)).where(IndexedFile.snapshot_id == snapshot_id)

    if language:
        base_query = base_query.where(IndexedFile.language == language)
        count_query = count_query.where(IndexedFile.language == language)
    if parse_status:
        base_query = base_query.where(IndexedFile.parse_status == parse_status)
        count_query = count_query.where(IndexedFile.parse_status == parse_status)
    if path_prefix:
        prefix_filter = f"{path_prefix.lstrip('/')}%"
        base_query = base_query.where(IndexedFile.path.ilike(prefix_filter))
        count_query = count_query.where(IndexedFile.path.ilike(prefix_filter))

    total = int(session.scalar(count_query) or 0)
    items = list(
        session.scalars(base_query.order_by(asc(IndexedFile.path)).limit(limit).offset(offset))
    )
    return items, total


def list_snapshot_symbols(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
    symbol_type: str | None = None,
    language: str | None = None,
    search: str | None = None,
) -> tuple[list[tuple[Symbol, str, str]], int]:
    """Return paginated symbols joined with their file path and language."""
    base_query = (
        select(Symbol, IndexedFile.path, IndexedFile.language)
        .join(IndexedFile, Symbol.file_id == IndexedFile.id)
        .where(Symbol.snapshot_id == snapshot_id)
    )
    count_query = (
        select(func.count(Symbol.id))
        .join(IndexedFile, Symbol.file_id == IndexedFile.id)
        .where(Symbol.snapshot_id == snapshot_id)
    )

    if symbol_type:
        base_query = base_query.where(Symbol.symbol_type == symbol_type)
        count_query = count_query.where(Symbol.symbol_type == symbol_type)
    if language:
        base_query = base_query.where(IndexedFile.language == language)
        count_query = count_query.where(IndexedFile.language == language)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        cond = or_(
            Symbol.name.ilike(pattern),
            Symbol.qualified_name.ilike(pattern),
            IndexedFile.path.ilike(pattern),
        )
        base_query = base_query.where(cond)
        count_query = count_query.where(cond)

    total = int(session.scalar(count_query) or 0)
    rows = session.execute(
        base_query.order_by(asc(IndexedFile.path), asc(Symbol.start_line), asc(Symbol.name))
        .limit(limit)
        .offset(offset)
    ).all()
    items = [(row[0], str(row[1]), str(row[2])) for row in rows]
    return items, total


def load_base_snapshot_data(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
) -> dict[str, BaseSnapshotFileData]:
    """Load persisted files, chunks, and symbols from a base snapshot keyed by file path."""
    files = list(
        session.scalars(
            select(IndexedFile)
            .where(IndexedFile.snapshot_id == snapshot_id)
            .order_by(asc(IndexedFile.path))
        )
    )
    if not files:
        return {}

    chunks = list(
        session.scalars(
            select(CodeChunk)
            .where(CodeChunk.snapshot_id == snapshot_id)
            .order_by(asc(CodeChunk.file_id), asc(CodeChunk.chunk_index))
        )
    )
    symbols = list(
        session.scalars(
            select(Symbol)
            .where(Symbol.snapshot_id == snapshot_id)
            .order_by(asc(Symbol.file_id), asc(Symbol.start_line), asc(Symbol.start_byte))
        )
    )
    chunks_by_file: dict[uuid.UUID, list[CodeChunk]] = {}
    for c in chunks:
        chunks_by_file.setdefault(c.file_id, []).append(c)

    symbols_by_file: dict[uuid.UUID, list[Symbol]] = {}
    for s in symbols:
        symbols_by_file.setdefault(s.file_id, []).append(s)

    return {
        f.path: BaseSnapshotFileData(
            file=f,
            chunks=chunks_by_file.get(f.id, []),
            symbols=symbols_by_file.get(f.id, []),
        )
        for f in files
    }


def list_repository_snapshots(
    session: Session,
    *,
    repository_id: uuid.UUID,
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[Snapshot], int]:
    """List snapshots for a repository ordered newest-first."""
    total = int(
        session.scalar(
            select(func.count(Snapshot.id)).where(Snapshot.repository_id == repository_id)
        )
        or 0
    )
    items = list(
        session.scalars(
            select(Snapshot)
            .where(Snapshot.repository_id == repository_id)
            .order_by(desc(Snapshot.created_at), desc(Snapshot.id))
            .limit(limit)
            .offset(offset)
        )
    )
    return items, total


def set_snapshot_retention_protection(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    protected: bool,
) -> Snapshot:
    """Toggle explicit retention protection via SnapshotRetentionPin (keeps Snapshot immutable)."""
    repo = _lock_repository_for_update(session, repository_id)
    if repo is None:
        raise NotFoundError(
            f"Repository '{repository_id}' was not found.",
            code="repository_not_found",
        )
    snap = session.scalar(
        select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.repository_id == repository_id)
    )
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{snapshot_id}' was not found for repository '{repository_id}'.",
            code="snapshot_not_found",
        )
    existing_pin = session.get(SnapshotRetentionPin, snapshot_id)
    if protected and existing_pin is None:
        session.add(SnapshotRetentionPin(snapshot_id=snapshot_id, pinned_at=utcnow()))
    elif not protected and existing_pin is not None:
        session.delete(existing_pin)
    session.flush()
    return snap


def list_pinned_snapshot_ids(
    session: Session,
    *,
    repository_id: uuid.UUID,
) -> set[uuid.UUID]:
    """Return snapshot IDs explicitly pinned against retention cleanup."""
    rows = session.scalars(
        select(SnapshotRetentionPin.snapshot_id)
        .join(Snapshot, Snapshot.id == SnapshotRetentionPin.snapshot_id)
        .where(Snapshot.repository_id == repository_id)
    )
    return set(rows)


def _collect_protected_snapshot_ids(
    session: Session,
    *,
    repository_id: uuid.UUID,
    repo_latest_snapshot_id: uuid.UUID | None,
) -> set[uuid.UUID]:
    protected: set[uuid.UUID] = set()
    if repo_latest_snapshot_id is not None:
        protected.add(repo_latest_snapshot_id)

    protected.update(list_pinned_snapshot_ids(session, repository_id=repository_id))

    for active_job in session.scalars(
        select(IndexingJob).where(
            IndexingJob.repository_id == repository_id,
            IndexingJob.status.in_(["queued", "running"]),
        )
    ):
        if active_job.snapshot_id is not None:
            protected.add(active_job.snapshot_id)
        if active_job.base_snapshot_id is not None:
            protected.add(active_job.base_snapshot_id)

    for active_emb in session.scalars(
        select(EmbeddingJob).where(
            EmbeddingJob.repository_id == repository_id,
            EmbeddingJob.status.in_(["queued", "running"]),
        )
    ):
        protected.add(active_emb.snapshot_id)
        # Keep the immediate base cache available until follow-up embeddings finish.
        parent_id = session.scalar(
            select(Snapshot.parent_snapshot_id).where(Snapshot.id == active_emb.snapshot_id)
        )
        if parent_id is not None:
            protected.add(parent_id)

    return protected


def delete_snapshot_safely(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> None:
    """Delete a historical snapshot if not active, in-flight, or retention-protected."""
    repo = session.scalar(
        select(Repository).where(Repository.id == repository_id).with_for_update()
    )
    if repo is None:
        raise NotFoundError(
            f"Repository '{repository_id}' was not found.",
            code="repository_not_found",
        )
    snap = session.scalar(
        select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.repository_id == repository_id)
    )
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{snapshot_id}' was not found for repository '{repository_id}'.",
            code="snapshot_not_found",
        )

    protected_ids = _collect_protected_snapshot_ids(
        session,
        repository_id=repository_id,
        repo_latest_snapshot_id=repo.latest_snapshot_id,
    )
    is_pinned = session.get(SnapshotRetentionPin, snap.id) is not None
    if snap.id in protected_ids or snap.status == "indexing" or is_pinned:
        raise ConflictError(
            f"Snapshot '{snapshot_id}' is protected or active and cannot be deleted.",
            code="snapshot_protected",
            details={
                "snapshot_id": str(snapshot_id),
                "is_latest": snap.id == repo.latest_snapshot_id,
                "retention_protected": is_pinned,
                "status": snap.status,
            },
        )
    session.delete(snap)
    session.flush()


def cleanup_repository_snapshots(
    session: Session,
    *,
    repository_id: uuid.UUID,
    retention_count: int,
    max_age_days: int = 30,
) -> SnapshotRetentionCleanupResult:
    """Apply configurable snapshot retention while preserving active and pinned snapshots."""
    repo = session.scalar(
        select(Repository).where(Repository.id == repository_id).with_for_update()
    )
    if repo is None:
        raise NotFoundError(
            f"Repository '{repository_id}' was not found.",
            code="repository_not_found",
        )

    protected_ids = _collect_protected_snapshot_ids(
        session,
        repository_id=repository_id,
        repo_latest_snapshot_id=repo.latest_snapshot_id,
    )
    all_snaps = list(
        session.scalars(
            select(Snapshot)
            .where(Snapshot.repository_id == repository_id)
            .order_by(desc(Snapshot.created_at), desc(Snapshot.id))
        )
    )

    completed_kept = 0
    for snap in all_snaps:
        if snap.status == "indexing":
            protected_ids.add(snap.id)
        if snap.status == "completed" and completed_kept < max(1, retention_count):
            protected_ids.add(snap.id)
            completed_kept += 1

    age_cutoff = utcnow() - timedelta(days=max_age_days) if max_age_days > 0 else None

    deleted_ids: list[uuid.UUID] = []
    preserved_ids: list[uuid.UUID] = []
    for snap in all_snaps:
        if snap.id in protected_ids:
            preserved_ids.append(snap.id)
            continue
        # Any completed snapshot beyond retention_count is eligible; failed/cancelled snapshots
        # older than age_cutoff (or if max_age_days == 0, immediately) are also eligible.
        if snap.status == "completed" or age_cutoff is None or snap.created_at < age_cutoff:
            session.delete(snap)
            deleted_ids.append(snap.id)
        else:
            preserved_ids.append(snap.id)

    session.flush()
    return SnapshotRetentionCleanupResult(
        deleted_snapshot_ids=deleted_ids,
        preserved_snapshot_ids=preserved_ids,
        deleted_count=len(deleted_ids),
        preserved_count=len(preserved_ids),
    )
