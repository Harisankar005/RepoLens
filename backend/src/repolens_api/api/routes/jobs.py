"""Indexing job status and cancellation endpoints."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends
from redis.exceptions import RedisError

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.api.schemas import JobSummary
from repolens_api.core.exceptions import NotFoundError
from repolens_api.db.repository_store import get_job, request_job_cancellation
from repolens_api.db.session import Database
from repolens_api.worker.queue import RedisJobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


@router.get(
    "/{job_id}",
    response_model=JobSummary,
    summary="Get indexing job lifecycle status and real-time pipeline progress",
)
async def get_indexing_job(
    job_id: uuid.UUID,
    db: Database = Depends(get_database),
) -> JobSummary:
    """Return authoritative job status, stage, progress counters, and elapsed time."""
    job = await db.run_in_session(lambda session: get_job(session, job_id))
    if job is None:
        raise NotFoundError(f"Indexing job '{job_id}' was not found.", code="job_not_found")
    return JobSummary.from_orm_model(job)


@router.post(
    "/{job_id}/cancel",
    response_model=JobSummary,
    summary="Request cooperative cancellation of a queued or running indexing job",
)
async def cancel_indexing_job(
    job_id: uuid.UUID,
    db: Database = Depends(get_database),
    queue: RedisJobQueue = Depends(get_job_queue),
) -> JobSummary:
    """Mark job cancellation in PostgreSQL and notify active workers via Redis."""
    job = await db.run_in_session(lambda session: request_job_cancellation(session, job_id=job_id))
    if job.status == "running":
        try:
            await queue.set_cancel_flag(job_id)
        except (RedisError, OSError) as exc:
            logger.warning(
                "Cancellation recorded in Postgres; Redis signal failed",
                extra={"job_id": str(job_id), "error_type": type(exc).__name__},
            )
    return JobSummary.from_orm_model(job)
