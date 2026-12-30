"""Redis Streams job queue, cancellation flags, and worker heartbeat registry."""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as redis_async
from redis.exceptions import RedisError, ResponseError

logger = logging.getLogger(__name__)

STREAM_KEY = "repolens:indexing:jobs"
CONSUMER_GROUP = "repolens-workers"
CANCEL_KEY_PREFIX = "repolens:jobs:cancel:"
DISPATCH_LOCK_PREFIX = "repolens:jobs:dispatched:"
WORKER_HEARTBEAT_PREFIX = "repolens:workers:heartbeat:"


@dataclass(frozen=True, slots=True)
class QueuedMessage:
    """Single Redis Stream entry representing a dispatched indexing job."""

    message_id: str
    job_id: uuid.UUID
    raw_fields: dict[str, str]


@dataclass(frozen=True, slots=True)
class WorkerHeartbeatInfo:
    """Live worker telemetry published to Redis."""

    worker_id: str
    active_jobs: int
    concurrency: int
    updated_at: str


class RedisJobQueue:
    """Redis Streams queue coordinator with consumer groups and idempotent dispatch."""

    def __init__(self, redis_url: str, *, connect_timeout_seconds: float = 2.0) -> None:
        self._client = redis_async.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=connect_timeout_seconds,
            socket_timeout=max(5.0, connect_timeout_seconds),
        )

    async def aclose(self) -> None:
        """Close the underlying Redis connection pool."""
        await self._client.aclose()

    async def ensure_consumer_group(self) -> None:
        """Create the consumer group idempotently if it does not yet exist."""
        try:
            await self._client.xgroup_create(
                name=STREAM_KEY,
                groupname=CONSUMER_GROUP,
                id="0",
                mkstream=True,
            )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def enqueue_job(self, job_id: uuid.UUID, *, dedup_ttl_seconds: int = 30) -> str | None:
        """Push a job ID to the Redis Stream, guarding against tight reconciliation duplicates."""
        dedup_key = f"{DISPATCH_LOCK_PREFIX}{job_id}"
        acquired = await self._client.set(dedup_key, "1", nx=True, ex=dedup_ttl_seconds)
        if not acquired:
            return None
        msg_id = await self._client.xadd(
            STREAM_KEY,
            {
                "job_id": str(job_id),
                "enqueued_at": datetime.now(UTC).isoformat(),
            },
        )
        return str(msg_id)

    async def clear_dispatch_guard(self, job_id: uuid.UUID) -> None:
        """Remove dispatch deduplication key so an immediate retry can enqueue cleanly."""
        await self._client.delete(f"{DISPATCH_LOCK_PREFIX}{job_id}")

    async def read_jobs(
        self,
        *,
        consumer_name: str,
        count: int = 4,
        block_ms: int = 1000,
    ) -> list[QueuedMessage]:
        """Read new job messages from the Redis Streams consumer group."""
        response = await self._client.xreadgroup(
            groupname=CONSUMER_GROUP,
            consumername=consumer_name,
            streams={STREAM_KEY: ">"},
            count=count,
            block=block_ms,
        )
        return self._parse_stream_entries(response)

    async def claim_pending_jobs(
        self,
        *,
        consumer_name: str,
        min_idle_ms: int = 60_000,
        count: int = 4,
    ) -> list[QueuedMessage]:
        """Reclaim unacknowledged pending stream messages from crashed consumers."""
        claimed = await self._client.xautoclaim(
            name=STREAM_KEY,
            groupname=CONSUMER_GROUP,
            consumername=consumer_name,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
        if not claimed or len(claimed) < 2:
            return []
        entries = claimed[1]
        if not entries:
            return []
        return self._parse_stream_entries([(STREAM_KEY, entries)])

    async def ack_job(self, message_id: str) -> None:
        """Acknowledge a processed stream message."""
        await self._client.xack(STREAM_KEY, CONSUMER_GROUP, message_id)

    async def set_cancel_flag(self, job_id: uuid.UUID, *, ttl_seconds: int = 3600) -> None:
        """Publish a fast cancellation signal in Redis for running workers."""
        await self._client.set(f"{CANCEL_KEY_PREFIX}{job_id}", "1", ex=ttl_seconds)

    async def is_cancel_requested(self, job_id: uuid.UUID) -> bool:
        """Check whether fast cancellation was flagged for a job in Redis."""
        try:
            val = await self._client.get(f"{CANCEL_KEY_PREFIX}{job_id}")
            return str(val) == "1"
        except RedisError:
            return False

    async def clear_cancel_flag(self, job_id: uuid.UUID) -> None:
        """Clean up cancellation flag after job completion or cancellation."""
        with contextlib.suppress(RedisError):
            await self._client.delete(f"{CANCEL_KEY_PREFIX}{job_id}")

    async def publish_worker_heartbeat(
        self,
        *,
        worker_id: str,
        active_jobs: int,
        concurrency: int,
        ttl_seconds: int = 30,
    ) -> None:
        """Record live worker liveness metadata in Redis with a bounded TTL."""
        payload = json.dumps(
            {
                "worker_id": worker_id,
                "active_jobs": active_jobs,
                "concurrency": concurrency,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        await self._client.set(f"{WORKER_HEARTBEAT_PREFIX}{worker_id}", payload, ex=ttl_seconds)

    async def list_active_workers(self) -> list[WorkerHeartbeatInfo]:
        """Return currently active workers reporting non-expired heartbeats."""
        workers: list[WorkerHeartbeatInfo] = []
        async for key in self._client.scan_iter(match=f"{WORKER_HEARTBEAT_PREFIX}*"):
            raw = await self._client.get(key)
            if not raw:
                continue
            try:
                data: dict[str, Any] = json.loads(raw)
                workers.append(
                    WorkerHeartbeatInfo(
                        worker_id=str(data["worker_id"]),
                        active_jobs=int(data["active_jobs"]),
                        concurrency=int(data["concurrency"]),
                        updated_at=str(data["updated_at"]),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue
        workers.sort(key=lambda w: w.worker_id)
        return workers

    def _parse_stream_entries(self, raw_response: Any) -> list[QueuedMessage]:
        messages: list[QueuedMessage] = []
        if not raw_response:
            return messages
        for _stream_name, entries in raw_response:
            for message_id, fields in entries:
                job_raw = fields.get("job_id")
                if not job_raw:
                    continue
                try:
                    job_uuid = uuid.UUID(str(job_raw))
                except ValueError:
                    logger.warning(
                        "Skipping malformed job_id in Redis stream",
                        extra={"message_id": message_id, "job_id": job_raw},
                    )
                    continue
                messages.append(
                    QueuedMessage(
                        message_id=str(message_id),
                        job_id=job_uuid,
                        raw_fields={str(k): str(v) for k, v in fields.items()},
                    )
                )
        return messages
