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
    GraphEdge,
    GraphNode,
    IndexedFile,
    IndexingJob,
    Repository,
    Snapshot,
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


def create_indexing_job(
    session: Session,
    *,
    repository_id: uuid.UUID,
    requested_ref: str | None,
    max_attempts: int,
) -> IndexingJob:
    """Create a queued indexing job, rejecting duplicate active jobs for the repository."""
    now = utcnow()
    job = IndexingJob(
        repository_id=repository_id,
        requested_ref=requested_ref,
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
            session.flush()
        return job
    except IntegrityError as exc:
        active = session.scalar(
            select(IndexingJob)
            .where(
                IndexingJob.repository_id == repository_id,
                IndexingJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        details: dict[str, object] = {"repository_id": str(repository_id)}
        if active is not None:
            details["active_job_id"] = str(active.id)
            details["active_status"] = active.status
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
        .order_by(desc(IndexingJob.created_at))
        .limit(1)
    )


def claim_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    worker_id: str,
) -> IndexingJob | None:
    """Atomically claim a queued job for execution if ready and not cancelled."""
    now = utcnow()
    job = session.scalar(
        select(IndexingJob)
        .where(
            IndexingJob.id == job_id,
            IndexingJob.status == "queued",
            or_(IndexingJob.next_retry_at.is_(None), IndexingJob.next_retry_at <= now),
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
) -> None:
    """Transition an indexing job to completed after verifying attempt ownership."""
    now = utcnow()
    updated_id = session.execute(
        update(IndexingJob)
        .where(
            IndexingJob.id == job_id,
            IndexingJob.status == "running",
            IndexingJob.attempt_token == attempt_token,
            IndexingJob.cancel_requested.is_(False),
        )
        .values(
            status="completed",
            current_stage="completed",
            snapshot_id=snapshot_id,
            discovered_files=discovered_files,
            processed_files=processed_files,
            produced_chunks=produced_chunks,
            extracted_symbols=extracted_symbols,
            attempt_token=None,
            worker_id=None,
            heartbeat_at=now,
            completed_at=now,
            updated_at=now,
            error_code=None,
            error_message=None,
            retryable=False,
        )
        .returning(IndexingJob.id)
    ).scalar_one_or_none()
    if updated_id is None:
        raise StaleAttemptError(
            f"Completion rejected: job '{job_id}' ownership was lost or cancelled.",
            details={"job_id": str(job_id), "attempt_token": str(attempt_token)},
        )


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
    """Mark a running job for retry or failure only if attempt_token still owns it."""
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

    if job.cancel_requested:
        job.status = "cancelled"
        job.current_stage = "cancelled"
        job.completed_at = now
        job.attempt_token = None
        job.worker_id = None
        job.heartbeat_at = None
        job.updated_at = now
        session.flush()
        return "cancelled"

    if retryable and job.attempt_count < job.max_attempts:
        delay_seconds = backoff_base_seconds * (2 ** max(0, job.attempt_count - 1))
        job.status = "queued"
        job.current_stage = "queued"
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
    return "failed"


def mark_job_cancelled(
    session: Session,
    *,
    job_id: uuid.UUID,
    attempt_token: uuid.UUID,
    snapshot_id: uuid.UUID | None = None,
) -> None:
    """Finalize a cooperatively cancelled job only if attempt_token still owns it."""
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
    """Recover running jobs whose worker heartbeat expired and invalidate stale attempt tokens."""
    now = utcnow()
    stale_jobs = list(
        session.scalars(
            select(IndexingJob)
            .where(
                IndexingJob.status == "running",
                IndexingJob.heartbeat_at.is_not(None),
                IndexingJob.heartbeat_at < stale_before,
            )
            .with_for_update(skip_locked=True)
        )
    )
    outcomes: list[tuple[uuid.UUID, str]] = []
    for job in stale_jobs:
        if job.snapshot_id is not None:
            session.execute(
                update(Snapshot)
                .where(Snapshot.id == job.snapshot_id, Snapshot.status == "indexing")
                .values(status="failed", completed_at=now)
            )

        if job.cancel_requested:
            job.status = "cancelled"
            job.current_stage = "cancelled"
            job.completed_at = now
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.updated_at = now
            outcomes.append((job.id, "cancelled"))
            continue

        if job.attempt_count < job.max_attempts:
            delay_seconds = backoff_base_seconds * (2 ** max(0, job.attempt_count - 1))
            job.status = "queued"
            job.current_stage = "queued"
            job.snapshot_id = None
            job.attempt_token = None
            job.worker_id = None
            job.heartbeat_at = None
            job.next_retry_at = now + timedelta(seconds=delay_seconds)
            job.error_code = "worker_stale_timeout"
            job.error_message = "Worker heartbeat expired; job rescheduled for retry."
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
                "Worker heartbeat expired and maximum retry attempts were exhausted."
            )
            job.retryable = False
            job.updated_at = now
            outcomes.append((job.id, "failed"))

    session.flush()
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
) -> Snapshot:
    """Persist an indexed snapshot and promote it atomically as the repository's latest."""
    import time

    resolved_graph_nodes = graph_nodes or []
    resolved_graph_edges = graph_edges or []
    now = utcnow()
    total_source_bytes = sum(f.size_bytes for f in files)
    snapshot = Snapshot(
        repository_id=repository_id,
        commit_sha=commit_sha,
        branch_or_ref=branch_or_ref,
        status="indexing",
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
) -> Snapshot:
    """Atomically verify job ownership & non-cancellation, publish snapshot, and complete job.

    Locks the indexing_jobs row FOR UPDATE before creating any snapshot/file/chunk/symbol rows.
    If ownership was lost or cancellation was requested, no snapshot is published and the
    transaction is aborted cleanly.
    """
    if statement_timeout_ms is not None and statement_timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}"))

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
    )
    mark_job_completed(
        session,
        job_id=job_id,
        attempt_token=attempt_token,
        snapshot_id=snapshot.id,
        discovered_files=len(files),
        processed_files=len(files),
        produced_chunks=len(chunks),
        extracted_symbols=len(symbols),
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
            .order_by(desc(Repository.updated_at))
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
