"""Shared repository-scoped snapshot validation."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from repolens_api.core.exceptions import ConflictError, NotFoundError
from repolens_api.db.models import Repository, Snapshot
from repolens_api.db.repository_store import get_repository


def resolve_snapshot_for_repository(
    session: Session, repo: Repository, snapshot_id: uuid.UUID | None
) -> Snapshot | None:
    """Resolve a completed snapshot; None means the repository has not been indexed."""
    target_id = snapshot_id or repo.latest_snapshot_id
    if target_id is None:
        return None
    snap = session.scalar(
        select(Snapshot).where(Snapshot.id == target_id, Snapshot.repository_id == repo.id)
    )
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{target_id}' was not found for repository '{repo.id}'.",
            code="snapshot_not_found",
        )
    if snap.status != "completed":
        raise ConflictError(
            f"Snapshot '{snap.id}' is not completed (status='{snap.status}').",
            code="snapshot_not_ready",
            details={"snapshot_id": str(snap.id), "status": snap.status},
        )
    return snap


def resolve_completed_snapshot(
    session: Session, *, repo_id: uuid.UUID, snapshot_id: uuid.UUID | None
) -> tuple[Repository, Snapshot]:
    repo = get_repository(session, repo_id)
    if repo is None:
        raise NotFoundError(f"Repository '{repo_id}' was not found.", code="repository_not_found")
    snap = resolve_snapshot_for_repository(session, repo, snapshot_id)
    if snap is None:
        raise ConflictError(
            f"Repository '{repo.owner}/{repo.name}' has no completed snapshot yet.",
            code="snapshot_not_ready",
            details={"repository_id": str(repo_id)},
        )
    return repo, snap
