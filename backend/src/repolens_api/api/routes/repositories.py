"""Repository submission, listing, file/symbol inspection, and reindexing endpoints."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, Query, status
from redis.exceptions import RedisError

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.api.schemas import (
    CreateRepositoryRequest,
    IndexedFileItem,
    JobSummary,
    LanguageStatResponse,
    PaginatedFilesResponse,
    PaginatedRepositoriesResponse,
    PaginatedSnapshotsResponse,
    PaginatedSymbolsResponse,
    ReindexRepositoryRequest,
    RepositoryDetailResponse,
    RepositorySubmissionResponse,
    RepositorySummary,
    SnapshotCleanupRequest,
    SnapshotCleanupResponse,
    SnapshotRetentionProtectRequest,
    SnapshotSummary,
    SymbolItem,
)
from repolens_api.api.snapshots import resolve_snapshot_for_repository
from repolens_api.core.config import Settings, get_settings
from repolens_api.core.exceptions import NotFoundError
from repolens_api.db.repository_store import (
    cleanup_repository_snapshots,
    create_indexing_job,
    delete_snapshot_safely,
    get_latest_job_for_repository,
    get_latest_jobs_for_repositories,
    get_repository,
    get_snapshot_language_distribution,
    list_pinned_snapshot_ids,
    list_repositories,
    list_repository_snapshots,
    list_snapshot_files,
    list_snapshot_symbols,
    set_snapshot_retention_protection,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.ingestion import validate_git_ref, validate_github_url
from repolens_api.worker.queue import RedisJobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/repositories", tags=["repositories"])


@router.post(
    "",
    response_model=RepositorySubmissionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a public GitHub repository for asynchronous AST indexing",
)
async def submit_repository(
    payload: CreateRepositoryRequest,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> RepositorySubmissionResponse:
    """Validate GitHub URL, register repository/job in Postgres, and dispatch to Redis."""
    canonical = validate_github_url(payload.url)
    validated_ref = validate_git_ref(payload.branch_or_ref)

    def _create_records(session):  # type: ignore[no-untyped-def]
        repo = upsert_repository(
            session,
            canonical_url=canonical.canonical_url,
            owner=canonical.owner,
            name=canonical.name,
        )
        job = create_indexing_job(
            session,
            repository_id=repo.id,
            requested_ref=validated_ref,
            max_attempts=settings.job_max_attempts,
        )
        repo_obj = get_repository(session, repo.id) or repo
        return repo_obj, job

    repo_obj, job = await db.run_in_session(_create_records)

    queue_dispatched = False
    try:
        await queue.ensure_consumer_group()
        await queue.enqueue_job(job.id)
        queue_dispatched = True
    except (RedisError, OSError) as exc:
        logger.warning(
            "Job persisted to Postgres but Redis dispatch failed; "
            "worker reconciliation will pick it up",
            extra={"job_id": str(job.id), "error_type": type(exc).__name__},
        )

    return RepositorySubmissionResponse(
        repository=RepositorySummary.from_orm_model(repo_obj, latest_job=job),
        job=JobSummary.from_orm_model(job),
        queue_dispatched=queue_dispatched,
    )


@router.get(
    "",
    response_model=PaginatedRepositoriesResponse,
    summary="List registered repositories with latest snapshot and job summaries",
)
async def get_repositories(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None, max_length=200),
    db: Database = Depends(get_database),
) -> PaginatedRepositoriesResponse:
    """Return paginated repositories ordered by most recently updated."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repos, total = list_repositories(session, limit=limit, offset=offset, search=search)
        latest_jobs = get_latest_jobs_for_repositories(session, [repo.id for repo in repos])
        summaries = [
            RepositorySummary.from_orm_model(
                repo,
                latest_job=latest_jobs.get(repo.id),
            )
            for repo in repos
        ]
        return summaries, total

    summaries, total = await db.run_in_session(_fetch)
    return PaginatedRepositoriesResponse(
        items=summaries,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{repo_id}",
    response_model=RepositoryDetailResponse,
    summary="Get repository metadata, latest snapshot summary, and language distribution",
)
async def get_repository_detail(
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID | None = Query(default=None),
    db: Database = Depends(get_database),
) -> RepositoryDetailResponse:
    """Return repository metadata, active/latest job, and indexed language breakdown."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        latest_job = get_latest_job_for_repository(session, repo.id)
        snapshot = resolve_snapshot_for_repository(session, repo, snapshot_id)
        lang_stats = (
            get_snapshot_language_distribution(session, snapshot_id=snapshot.id)
            if snapshot is not None
            else []
        )
        return repo, latest_job, lang_stats

    repo, latest_job, lang_stats = await db.run_in_session(_fetch)
    return RepositoryDetailResponse(
        repository=RepositorySummary.from_orm_model(repo, latest_job=latest_job),
        language_distribution=[LanguageStatResponse.from_stat(s) for s in lang_stats],
    )


@router.get(
    "/{repo_id}/files",
    response_model=PaginatedFilesResponse,
    summary="List paginated indexed files for a repository snapshot",
)
async def get_repository_files(
    repo_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    language: str | None = Query(default=None, max_length=64),
    parse_status: str | None = Query(default=None, max_length=32),
    path_prefix: str | None = Query(default=None, max_length=256),
    snapshot_id: uuid.UUID | None = Query(default=None),
    db: Database = Depends(get_database),
) -> PaginatedFilesResponse:
    """Return paginated indexed files from the latest completed snapshot (or specified snapshot)."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        snapshot = resolve_snapshot_for_repository(session, repo, snapshot_id)
        if snapshot is None:
            return None, [], 0
        target_snapshot = snapshot.id
        items, total = list_snapshot_files(
            session,
            snapshot_id=target_snapshot,
            limit=limit,
            offset=offset,
            language=language,
            parse_status=parse_status,
            path_prefix=path_prefix,
        )
        return target_snapshot, items, total

    target_snapshot, items, total = await db.run_in_session(_fetch)
    return PaginatedFilesResponse(
        snapshot_id=target_snapshot,
        items=[IndexedFileItem.from_orm_model(f) for f in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{repo_id}/symbols",
    response_model=PaginatedSymbolsResponse,
    summary="List paginated AST-extracted symbols for a repository snapshot",
)
async def get_repository_symbols(
    repo_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    symbol_type: str | None = Query(default=None, max_length=64),
    language: str | None = Query(default=None, max_length=64),
    q: str | None = Query(default=None, max_length=200),
    snapshot_id: uuid.UUID | None = Query(default=None),
    db: Database = Depends(get_database),
) -> PaginatedSymbolsResponse:
    """Return paginated extracted symbols with exact file paths, lines, and byte spans."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        snapshot = resolve_snapshot_for_repository(session, repo, snapshot_id)
        if snapshot is None:
            return None, [], 0
        target_snapshot = snapshot.id
        rows, total = list_snapshot_symbols(
            session,
            snapshot_id=target_snapshot,
            limit=limit,
            offset=offset,
            symbol_type=symbol_type,
            language=language,
            search=q,
        )
        return target_snapshot, rows, total

    target_snapshot, rows, total = await db.run_in_session(_fetch)
    return PaginatedSymbolsResponse(
        snapshot_id=target_snapshot,
        items=[SymbolItem.from_row(sym, path, lang) for sym, path, lang in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{repo_id}/reindex",
    response_model=RepositorySubmissionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Trigger an incremental or full re-indexing job for an existing repository",
)
async def reindex_repository(
    repo_id: uuid.UUID,
    payload: ReindexRepositoryRequest | None = None,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> RepositorySubmissionResponse:
    """Schedule a new incremental or full indexing run for an existing repository."""
    requested_ref = validate_git_ref(payload.branch_or_ref if payload else None)
    requested_mode = payload.mode if payload else "auto"

    def _create(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        effective_ref = requested_ref if requested_ref is not None else repo.default_branch
        job = create_indexing_job(
            session,
            repository_id=repo.id,
            requested_ref=effective_ref,
            max_attempts=settings.job_max_attempts,
            indexing_mode=requested_mode,
            trigger_source="manual",
        )
        return repo, job

    repo, job = await db.run_in_session(_create)

    queue_dispatched = False
    try:
        await queue.ensure_consumer_group()
        await queue.enqueue_job(job.id)
        queue_dispatched = True
    except (RedisError, OSError) as exc:
        logger.warning(
            "Reindex job persisted to Postgres but Redis dispatch failed; "
            "worker reconciliation will pick it up",
            extra={"job_id": str(job.id), "error_type": type(exc).__name__},
        )

    return RepositorySubmissionResponse(
        repository=RepositorySummary.from_orm_model(repo, latest_job=job),
        job=JobSummary.from_orm_model(job),
        queue_dispatched=queue_dispatched,
    )


@router.get(
    "/{repo_id}/snapshots",
    response_model=PaginatedSnapshotsResponse,
    summary="List commit-pinned snapshots and incremental diff lineage for a repository",
)
async def get_repository_snapshots(
    repo_id: uuid.UUID,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Database = Depends(get_database),
) -> PaginatedSnapshotsResponse:
    """Return paginated historical and active snapshots ordered newest-first."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        items, total = list_repository_snapshots(
            session, repository_id=repo.id, limit=limit, offset=offset
        )
        pinned_ids = list_pinned_snapshot_ids(session, repository_id=repo.id)
        return repo, items, total, pinned_ids

    repo, items, total, pinned_ids = await db.run_in_session(_fetch)
    return PaginatedSnapshotsResponse(
        repository_id=repo.id,
        latest_snapshot_id=repo.latest_snapshot_id,
        items=[
            SnapshotSummary.from_orm_model(s, retention_protected=(s.id in pinned_ids))
            for s in items
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{repo_id}/snapshots/{snapshot_id}/protect",
    response_model=SnapshotSummary,
    summary="Pin or unpin a snapshot from automatic retention cleanup",
)
async def protect_repository_snapshot(
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    payload: SnapshotRetentionProtectRequest,
    db: Database = Depends(get_database),
) -> SnapshotSummary:
    """Toggle retention_protected pin on a repository snapshot."""

    def _update(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        return set_snapshot_retention_protection(
            session,
            repository_id=repo.id,
            snapshot_id=snapshot_id,
            protected=payload.protected,
        )

    snap = await db.run_in_session(_update)
    return SnapshotSummary.from_orm_model(snap, retention_protected=payload.protected)


@router.delete(
    "/{repo_id}/snapshots/{snapshot_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an inactive historical snapshot",
)
async def delete_repository_snapshot(
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    db: Database = Depends(get_database),
) -> None:
    """Safely delete an unprotected historical snapshot (rejects active/pinned snapshots)."""
    await db.run_in_session(
        lambda session: delete_snapshot_safely(
            session, repository_id=repo_id, snapshot_id=snapshot_id
        )
    )


@router.post(
    "/{repo_id}/snapshots/cleanup",
    response_model=SnapshotCleanupResponse,
    summary="Execute configurable snapshot retention cleanup with active-snapshot protection",
)
async def cleanup_snapshots_endpoint(
    repo_id: uuid.UUID,
    payload: SnapshotCleanupRequest | None = None,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> SnapshotCleanupResponse:
    """Prune eligible old snapshots beyond retention bounds while protecting active ones."""
    ret_count = (
        payload.retention_count
        if payload and payload.retention_count is not None
        else settings.snapshot_retention_count
    )
    max_age = (
        payload.max_age_days
        if payload and payload.max_age_days is not None
        else settings.snapshot_retention_max_age_days
    )
    res = await db.run_in_session(
        lambda session: cleanup_repository_snapshots(
            session,
            repository_id=repo_id,
            retention_count=ret_count,
            max_age_days=max_age,
        )
    )
    return SnapshotCleanupResponse(
        repository_id=repo_id,
        deleted_snapshot_ids=res.deleted_snapshot_ids,
        preserved_snapshot_ids=res.preserved_snapshot_ids,
        deleted_count=res.deleted_count,
        preserved_count=res.preserved_count,
    )
