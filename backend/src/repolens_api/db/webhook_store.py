"""Durable GitHub webhook verification, deduplication, ordering, and job coalescing."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from repolens_api.core.exceptions import ValidationError
from repolens_api.db.base import utcnow
from repolens_api.db.models import IndexingJob, Repository, Snapshot, WebhookDelivery
from repolens_api.ingestion.url_validator import validate_git_ref, validate_github_url

_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
_ZERO_SHA_RE = re.compile(r"^0{40,64}$")
_SUPPORTED_EVENTS = frozenset({"ping", "push"})


@dataclass(frozen=True, slots=True)
class WebhookIngestionResult:
    """Outcome of processing and durably persisting a verified GitHub webhook delivery."""

    delivery_id: str
    event_type: str
    status: str
    status_reason: str | None
    repository_id: uuid.UUID | None
    indexing_job_id: uuid.UUID | None
    enqueue_job_id: uuid.UUID | None
    coalesced: bool


def verify_github_signature(
    *,
    secret: str,
    raw_body: bytes,
    signature_header: str | None,
) -> bool:
    """Verify `X-Hub-Signature-256` against unmodified request bytes in constant time."""
    if not secret or not signature_header:
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    provided_hex = signature_header[len(prefix) :].strip().lower()
    if len(provided_hex) != 64 or not all(c in "0123456789abcdef" for c in provided_hex):
        return False
    expected_hex = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_hex, provided_hex)


def _parse_commit_timestamp(raw_payload: dict[str, Any]) -> datetime | None:
    head = raw_payload.get("head_commit")
    if not isinstance(head, dict):
        return None
    raw_ts = head.get("timestamp")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    candidate = raw_ts.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _sanitize_webhook_metadata(
    raw_payload: dict[str, Any],
    *,
    full_name: str,
    branch_ref: str | None,
    before_sha: str | None,
    after_sha: str | None,
) -> dict[str, Any]:
    """Persist only minimal, non-secret audit metadata (never untrusted clone URLs)."""
    sender = raw_payload.get("sender")
    sender_login = (
        str(sender.get("login"))[:128]
        if isinstance(sender, dict) and sender.get("login") is not None
        else None
    )
    commits = raw_payload.get("commits")
    commit_count = len(commits) if isinstance(commits, list) else 0
    return {
        "repository_full_name": full_name,
        "branch_ref": branch_ref,
        "before_sha": before_sha,
        "after_sha": after_sha,
        "commit_count": commit_count,
        "sender_login": sender_login,
    }


def _extract_canonical_repo_full_name(raw_payload: dict[str, Any]) -> str:
    repo_obj = raw_payload.get("repository")
    if not isinstance(repo_obj, dict):
        raise ValidationError(
            "Webhook payload is missing repository metadata.",
            code="malformed_webhook_payload",
        )
    raw_full_name = repo_obj.get("full_name")
    if not isinstance(raw_full_name, str) or "/" not in raw_full_name:
        raise ValidationError(
            "Webhook payload repository.full_name must be '<owner>/<repo>'.",
            code="malformed_webhook_payload",
        )
    canonical = validate_github_url(f"https://github.com/{raw_full_name.strip()}")
    return f"{canonical.owner}/{canonical.name}"


def ingest_github_webhook_event(
    session: Session,
    *,
    delivery_id: str,
    event_type: str,
    raw_payload: dict[str, Any],
    max_attempts: int,
) -> WebhookIngestionResult:
    """Validate, deduplicate, persist, and coalesce a verified GitHub webhook delivery."""
    now = utcnow()
    existing_delivery = session.scalar(
        select(WebhookDelivery).where(WebhookDelivery.delivery_id == delivery_id)
    )
    if existing_delivery is not None:
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type=existing_delivery.event_type,
            status="duplicate",
            status_reason="delivery_already_processed",
            repository_id=existing_delivery.repository_id,
            indexing_job_id=existing_delivery.indexing_job_id,
            enqueue_job_id=None,
            coalesced=False,
        )

    if event_type == "ping":
        full_name = "unknown/unknown"
        if isinstance(raw_payload.get("repository"), dict):
            with contextlib.suppress(ValidationError):
                full_name = _extract_canonical_repo_full_name(raw_payload)
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="ping",
            repository_id=None,
            repository_full_name=full_name,
            signature_verified=True,
            status="accepted",
            status_reason="ping_pong",
            payload_json={"zen": str(raw_payload.get("zen", ""))[:200]},
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="ping",
            status="accepted",
            status_reason="ping_pong",
            repository_id=None,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    if event_type not in _SUPPORTED_EVENTS:
        full_name = "unknown/unknown"
        if isinstance(raw_payload.get("repository"), dict):
            with contextlib.suppress(ValidationError):
                full_name = _extract_canonical_repo_full_name(raw_payload)
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type=event_type[:64],
            repository_id=None,
            repository_full_name=full_name,
            signature_verified=True,
            status="ignored",
            status_reason="unsupported_event_type",
            payload_json={"event_type": event_type[:64]},
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type=event_type,
            status="ignored",
            status_reason="unsupported_event_type",
            repository_id=None,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    # Validate push payload structure & canonical repository identity (never trust clone URLs).
    full_name = _extract_canonical_repo_full_name(raw_payload)
    canonical_repo = validate_github_url(f"https://github.com/{full_name}")

    raw_ref = raw_payload.get("ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise ValidationError(
            "Push webhook payload is missing 'ref'.", code="malformed_webhook_payload"
        )

    raw_before = raw_payload.get("before")
    raw_after = raw_payload.get("after")
    before_sha = str(raw_before).strip().lower() if isinstance(raw_before, str) else None
    after_sha = str(raw_after).strip().lower() if isinstance(raw_after, str) else None
    commit_ts = _parse_commit_timestamp(raw_payload)

    repo = session.scalar(
        select(Repository)
        .where(Repository.canonical_url == canonical_repo.canonical_url)
        .with_for_update()
    )

    if not raw_ref.startswith("refs/heads/"):
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id if repo else None,
            repository_full_name=full_name,
            branch_ref=raw_ref[:255],
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64] if after_sha else None,
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="ignored",
            status_reason="non_branch_ref",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=raw_ref[:255],
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="ignored",
            status_reason="non_branch_ref",
            repository_id=repo.id if repo else None,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    branch = validate_git_ref(raw_ref[len("refs/heads/") :])
    if branch is None:
        raise ValidationError("Push webhook branch reference is empty.", code="invalid_git_ref")

    if after_sha is None or (
        not _SHA_HEX_RE.match(after_sha) and not _ZERO_SHA_RE.match(after_sha)
    ):
        raise ValidationError(
            "Push webhook payload has an invalid 'after' commit SHA.",
            code="malformed_webhook_payload",
        )

    if repo is None:
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=None,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="ignored",
            status_reason="repository_not_registered",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="ignored",
            status_reason="repository_not_registered",
            repository_id=None,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    if _ZERO_SHA_RE.match(after_sha):
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="ignored",
            status_reason="branch_deleted",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="ignored",
            status_reason="branch_deleted",
            repository_id=repo.id,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    if repo.default_branch and branch != repo.default_branch:
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="ignored",
            status_reason="non_tracked_branch",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="ignored",
            status_reason="non_tracked_branch",
            repository_id=repo.id,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    # Out-of-order and delayed push detection:
    # 1. Check if after_sha was already superseded by a newer completed snapshot.
    older_snap = session.scalar(
        select(Snapshot.id).where(
            Snapshot.repository_id == repo.id,
            Snapshot.commit_sha == after_sha,
            Snapshot.status == "completed",
            Snapshot.id != repo.latest_snapshot_id,
        )
    )
    # 2. Check prior accepted/coalesced deliveries on the same branch for timestamp inversion.
    superseding_delivery = session.scalar(
        select(WebhookDelivery.id)
        .where(
            WebhookDelivery.repository_id == repo.id,
            WebhookDelivery.event_type == "push",
            WebhookDelivery.branch_ref == branch,
            WebhookDelivery.status.in_(["accepted", "coalesced"]),
            WebhookDelivery.before_sha == after_sha,
        )
        .limit(1)
    )
    newer_timestamp_delivery = None
    if commit_ts is not None:
        newer_timestamp_delivery = session.scalar(
            select(WebhookDelivery.id)
            .where(
                WebhookDelivery.repository_id == repo.id,
                WebhookDelivery.event_type == "push",
                WebhookDelivery.branch_ref == branch,
                WebhookDelivery.status.in_(["accepted", "coalesced"]),
                WebhookDelivery.commit_timestamp.is_not(None),
                WebhookDelivery.commit_timestamp > commit_ts,
            )
            .limit(1)
        )

    if (
        older_snap is not None
        or superseding_delivery is not None
        or newer_timestamp_delivery is not None
    ):
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="out_of_order",
            status_reason="superseded_by_newer_commit",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="out_of_order",
            status_reason="superseded_by_newer_commit",
            repository_id=repo.id,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    # Coalesce into an existing queued job for this repository if present.
    queued_job = session.scalar(
        select(IndexingJob)
        .where(
            IndexingJob.repository_id == repo.id,
            IndexingJob.status == "queued",
        )
        .with_for_update()
    )
    if queued_job is not None:
        queued_job.requested_ref = branch
        queued_job.target_commit_sha = after_sha
        queued_job.coalesced_count += 1
        queued_job.updated_at = now
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="coalesced",
            status_reason="coalesced_into_queued_job",
            indexing_job_id=queued_job.id,
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="coalesced",
            status_reason="coalesced_into_queued_job",
            repository_id=repo.id,
            indexing_job_id=queued_job.id,
            enqueue_job_id=queued_job.id,
            coalesced=True,
        )

    # If already at latest commit and no running job exists, ignore cleanly.
    running_job = session.scalar(
        select(IndexingJob.id)
        .where(IndexingJob.repository_id == repo.id, IndexingJob.status == "running")
        .limit(1)
    )
    latest_snap = (
        session.get(Snapshot, repo.latest_snapshot_id)
        if repo.latest_snapshot_id is not None
        else None
    )
    if (
        running_job is None
        and latest_snap is not None
        and latest_snap.status == "completed"
        and latest_snap.commit_sha == after_sha
    ):
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="ignored",
            status_reason="already_at_target_commit",
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="ignored",
            status_reason="already_at_target_commit",
            repository_id=repo.id,
            indexing_job_id=None,
            enqueue_job_id=None,
            coalesced=False,
        )

    new_job = IndexingJob(
        repository_id=repo.id,
        requested_ref=branch,
        target_commit_sha=after_sha,
        indexing_mode="auto",
        trigger_source="webhook",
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
            session.add(new_job)
            session.flush()
    except IntegrityError:
        # Rare race if another worker created a queued job concurrently; coalesce onto it.
        queued_retry = session.scalar(
            select(IndexingJob)
            .where(IndexingJob.repository_id == repo.id, IndexingJob.status == "queued")
            .with_for_update()
        )
        if queued_retry is None:
            raise
        queued_retry.requested_ref = branch
        queued_retry.target_commit_sha = after_sha
        queued_retry.coalesced_count += 1
        queued_retry.updated_at = now
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type="push",
            repository_id=repo.id,
            repository_full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha[:64] if before_sha else None,
            after_sha=after_sha[:64],
            commit_timestamp=commit_ts,
            signature_verified=True,
            status="coalesced",
            status_reason="coalesced_into_queued_job",
            indexing_job_id=queued_retry.id,
            payload_json=_sanitize_webhook_metadata(
                raw_payload,
                full_name=full_name,
                branch_ref=branch,
                before_sha=before_sha,
                after_sha=after_sha,
            ),
            received_at=now,
            processed_at=now,
        )
        session.add(delivery)
        session.flush()
        return WebhookIngestionResult(
            delivery_id=delivery_id,
            event_type="push",
            status="coalesced",
            status_reason="coalesced_into_queued_job",
            repository_id=repo.id,
            indexing_job_id=queued_retry.id,
            enqueue_job_id=queued_retry.id,
            coalesced=True,
        )

    delivery = WebhookDelivery(
        delivery_id=delivery_id,
        event_type="push",
        repository_id=repo.id,
        repository_full_name=full_name,
        branch_ref=branch,
        before_sha=before_sha[:64] if before_sha else None,
        after_sha=after_sha[:64],
        commit_timestamp=commit_ts,
        signature_verified=True,
        status="accepted",
        status_reason="queued_incremental_sync",
        indexing_job_id=new_job.id,
        payload_json=_sanitize_webhook_metadata(
            raw_payload,
            full_name=full_name,
            branch_ref=branch,
            before_sha=before_sha,
            after_sha=after_sha,
        ),
        received_at=now,
        processed_at=now,
    )
    session.add(delivery)
    session.flush()
    new_job.webhook_delivery_id = delivery.id
    session.flush()

    return WebhookIngestionResult(
        delivery_id=delivery_id,
        event_type="push",
        status="accepted",
        status_reason="queued_incremental_sync",
        repository_id=repo.id,
        indexing_job_id=new_job.id,
        enqueue_job_id=new_job.id,
        coalesced=False,
    )


def list_webhook_deliveries(
    session: Session,
    *,
    repository_id: uuid.UUID,
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[WebhookDelivery], int]:
    """List recent sanitized webhook deliveries for a repository."""
    total = int(
        session.scalar(
            select(func.count(WebhookDelivery.id)).where(
                WebhookDelivery.repository_id == repository_id
            )
        )
        or 0
    )
    items = list(
        session.scalars(
            select(WebhookDelivery)
            .where(WebhookDelivery.repository_id == repository_id)
            .order_by(desc(WebhookDelivery.received_at))
            .limit(limit)
            .offset(offset)
        )
    )
    return items, total
