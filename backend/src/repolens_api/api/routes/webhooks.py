"""Secure GitHub webhook ingestion and repository delivery history endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from redis.exceptions import RedisError

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.api.schemas import (
    PaginatedWebhookDeliveriesResponse,
    WebhookDeliveryItem,
    WebhookReceiptResponse,
)
from repolens_api.core.config import Settings, get_settings
from repolens_api.core.exceptions import NotFoundError, RepoLensError, ValidationError
from repolens_api.db.repository_store import get_repository
from repolens_api.db.session import Database
from repolens_api.db.webhook_store import (
    ingest_github_webhook_event,
    list_webhook_deliveries,
    verify_github_signature,
)
from repolens_api.ingestion import (
    CanonicalGitHubRepo,
    resolve_remote_branch_head,
    validate_git_ref,
    validate_github_url,
)
from repolens_api.worker.queue import RedisJobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["webhooks"])


def resolve_remote_branch_head_for_webhook(
    repo: CanonicalGitHubRepo,
    branch: str,
) -> str | None:
    """Resolve current remote branch head outside DB transactions (injectable in tests)."""
    return resolve_remote_branch_head(repo, branch, timeout_seconds=3.0)


@router.post(
    "/webhooks/github",
    response_model=WebhookReceiptResponse,
    summary="Receive and validate signed GitHub push/ping webhook events",
)
async def receive_github_webhook(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> WebhookReceiptResponse:
    """Validate HMAC-SHA256 signature on raw body, deduplicate, persist, and coalesce."""
    if not settings.has_github_webhook_secret():
        raise RepoLensError(
            "GitHub webhook integration is not configured on this server.",
            code="webhook_secret_not_configured",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    content_length = request.headers.get("content-length")
    if content_length is not None:
        cl_stripped = content_length.strip()
        if not cl_stripped or not cl_stripped.isascii() or not cl_stripped.isdigit():
            raise RepoLensError(
                "Invalid Content-Length header.",
                code="invalid_content_length",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if int(cl_stripped) > settings.webhook_max_payload_bytes:
            raise RepoLensError(
                "Webhook payload exceeds maximum allowed size.",
                code="payload_too_large",
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            )

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > settings.webhook_max_payload_bytes:
            raise RepoLensError(
                "Webhook payload exceeds maximum allowed size.",
                code="payload_too_large",
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            )
        buf.extend(chunk)
    raw_body = bytes(buf)

    secret = settings.github_webhook_secret.get_secret_value().strip()  # type: ignore[union-attr]
    sig_header = request.headers.get("x-hub-signature-256")
    if not verify_github_signature(secret=secret, raw_body=raw_body, signature_header=sig_header):
        logger.warning(
            "Rejected GitHub webhook with invalid or missing HMAC signature",
            extra={"delivery_id": request.headers.get("x-github-delivery", "missing")[:128]},
        )
        raise RepoLensError(
            "Invalid or missing X-Hub-Signature-256 signature.",
            code="invalid_webhook_signature",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    event_type = (request.headers.get("x-github-event") or "").strip().lower()
    delivery_id = (request.headers.get("x-github-delivery") or "").strip()
    if not event_type or len(event_type) > 64:
        raise ValidationError(
            "Missing or invalid X-GitHub-Event header.",
            code="missing_github_event",
        )
    if not delivery_id or len(delivery_id) > 128:
        raise ValidationError(
            "Missing or invalid X-GitHub-Delivery header.",
            code="missing_github_delivery",
        )

    try:
        parsed_payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(
            "Webhook body must be valid UTF-8 JSON.",
            code="malformed_webhook_payload",
        ) from exc

    if not isinstance(parsed_payload, dict):
        raise ValidationError(
            "Webhook JSON body must be an object.",
            code="malformed_webhook_payload",
        )

    remote_head_sha: str | None = None
    if event_type == "push":
        raw_ref = parsed_payload.get("ref")
        repo_obj = parsed_payload.get("repository")
        if (
            isinstance(raw_ref, str)
            and raw_ref.startswith("refs/heads/")
            and isinstance(repo_obj, dict)
            and isinstance(repo_obj.get("full_name"), str)
            and "/" in str(repo_obj.get("full_name"))
        ):
            with contextlib.suppress(ValidationError):
                branch_candidate = validate_git_ref(raw_ref[len("refs/heads/") :])
                if branch_candidate is not None:
                    canonical_repo = validate_github_url(
                        f"https://github.com/{str(repo_obj['full_name']).strip()}"
                    )
                    remote_head_sha = await asyncio.to_thread(
                        resolve_remote_branch_head_for_webhook,
                        canonical_repo,
                        branch_candidate,
                    )

    result = await db.run_in_session(
        lambda session: ingest_github_webhook_event(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            raw_payload=parsed_payload,
            max_attempts=settings.job_max_attempts,
            remote_head_sha=remote_head_sha,
        )
    )

    queue_dispatched = False
    if result.enqueue_job_id is not None:
        try:
            await queue.ensure_consumer_group()
            await queue.enqueue_job(result.enqueue_job_id)
            queue_dispatched = True
        except (RedisError, OSError) as exc:
            logger.warning(
                "Webhook job persisted to Postgres; Redis dispatch deferred to reconciliation",
                extra={"job_id": str(result.enqueue_job_id), "error_type": type(exc).__name__},
            )

    response.status_code = (
        status.HTTP_200_OK
        if result.status == "duplicate" or result.event_type == "ping"
        else status.HTTP_202_ACCEPTED
    )
    return WebhookReceiptResponse(
        delivery_id=result.delivery_id,
        event_type=result.event_type,
        status=result.status,
        status_reason=result.status_reason,
        repository_id=result.repository_id,
        indexing_job_id=result.indexing_job_id,
        coalesced=result.coalesced,
        queue_dispatched=queue_dispatched,
    )


@router.get(
    "/repositories/{repo_id}/webhooks",
    response_model=PaginatedWebhookDeliveriesResponse,
    summary="List sanitized GitHub webhook deliveries recorded for a repository",
)
async def get_repository_webhooks(
    repo_id: uuid.UUID,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Database = Depends(get_database),
) -> PaginatedWebhookDeliveriesResponse:
    """Return paginated webhook delivery audit logs for a registered repository."""

    def _fetch(session):  # type: ignore[no-untyped-def]
        repo = get_repository(session, repo_id)
        if repo is None:
            raise NotFoundError(
                f"Repository '{repo_id}' was not found.",
                code="repository_not_found",
            )
        items, total = list_webhook_deliveries(
            session, repository_id=repo.id, limit=limit, offset=offset
        )
        return items, total

    items, total = await db.run_in_session(_fetch)
    return PaginatedWebhookDeliveriesResponse(
        repository_id=repo_id,
        items=[WebhookDeliveryItem.from_orm_model(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )
