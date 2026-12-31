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

EMBEDDING_STREAM_KEY = "repolens:embedding:jobs"
EMBEDDING_CONSUMER_GROUP = "repolens-embedding-workers"
EMBEDDING_CANCEL_KEY_PREFIX = "repolens:embedding_jobs:cancel:"
EMBEDDING_DISPATCH_LOCK_PREFIX = "repolens:embedding_jobs:dispatched:"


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
        """Create the indexing and embedding consumer groups idempotently."""
        for stream_name, group_name in (
            (STREAM_KEY, CONSUMER_GROUP),
            (EMBEDDING_STREAM_KEY, EMBEDDING_CONSUMER_GROUP),
        ):
            try:
                await self._client.xgroup_create(
                    name=stream_name,
                    groupname=group_name,
                    id="0",
                    mkstream=True,
                )
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise

    async def _enqueue_to_stream(
        self,
        *,
        stream_key: str,
        lock_prefix: str,
        job_id: uuid.UUID,
        dedup_ttl_seconds: int = 30,
    ) -> str | None:
        dedup_key = f"{lock_prefix}{job_id}"
        acquired = await self._client.set(dedup_key, "1", nx=True, ex=dedup_ttl_seconds)
        if not acquired:
            return None
        msg_id = await self._client.xadd(
            stream_key,
            {
                "job_id": str(job_id),
                "enqueued_at": datetime.now(UTC).isoformat(),
            },
        )
        return str(msg_id)

    async def enqueue_job(self, job_id: uuid.UUID, *, dedup_ttl_seconds: int = 30) -> str | None:
        """Push an indexing job ID to the Redis Stream, guarding against duplicates."""
        return await self._enqueue_to_stream(
            stream_key=STREAM_KEY,
            lock_prefix=DISPATCH_LOCK_PREFIX,
            job_id=job_id,
            dedup_ttl_seconds=dedup_ttl_seconds,
        )

    async def enqueue_embedding_job(
        self,
        job_id: uuid.UUID,
        *,
        dedup_ttl_seconds: int = 30,
    ) -> str | None:
        """Push an embedding job ID to the embedding Redis Stream."""
        return await self._enqueue_to_stream(
            stream_key=EMBEDDING_STREAM_KEY,
            lock_prefix=EMBEDDING_DISPATCH_LOCK_PREFIX,
            job_id=job_id,
            dedup_ttl_seconds=dedup_ttl_seconds,
        )

    async def clear_dispatch_guard(self, job_id: uuid.UUID) -> None:
        """Remove dispatch deduplication key so an immediate retry can enqueue cleanly."""
        await self._client.delete(f"{DISPATCH_LOCK_PREFIX}{job_id}")

    async def clear_embedding_dispatch_guard(self, job_id: uuid.UUID) -> None:
        """Remove embedding dispatch deduplication key for immediate retry."""
        await self._client.delete(f"{EMBEDDING_DISPATCH_LOCK_PREFIX}{job_id}")

    async def _read_stream_jobs(
        self,
        *,
        stream_key: str,
        group_name: str,
        consumer_name: str,
        count: int,
        block_ms: int,
    ) -> list[QueuedMessage]:
        response = await self._client.xreadgroup(
            groupname=group_name,
            consumername=consumer_name,
            streams={stream_key: ">"},
            count=count,
            block=block_ms,
        )
        return self._parse_stream_entries(response)

    async def read_jobs(
        self,
        *,
        consumer_name: str,
        count: int = 4,
        block_ms: int = 1000,
    ) -> list[QueuedMessage]:
        """Read new indexing job messages from the Redis Streams consumer group."""
        return await self._read_stream_jobs(
            stream_key=STREAM_KEY,
            group_name=CONSUMER_GROUP,
            consumer_name=consumer_name,
            count=count,
            block_ms=block_ms,
        )

    async def read_embedding_jobs(
        self,
        *,
        consumer_name: str,
        count: int = 4,
        block_ms: int = 500,
    ) -> list[QueuedMessage]:
        """Read new embedding job messages from the embedding Redis Stream."""
        return await self._read_stream_jobs(
            stream_key=EMBEDDING_STREAM_KEY,
            group_name=EMBEDDING_CONSUMER_GROUP,
            consumer_name=consumer_name,
            count=count,
            block_ms=block_ms,
        )

    async def _claim_stream_pending(
        self,
        *,
        stream_key: str,
        group_name: str,
        consumer_name: str,
        min_idle_ms: int,
        count: int,
    ) -> list[QueuedMessage]:
        claimed = await self._client.xautoclaim(
            name=stream_key,
            groupname=group_name,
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
        return self._parse_stream_entries([(stream_key, entries)])

    async def claim_pending_jobs(
        self,
        *,
        consumer_name: str,
        min_idle_ms: int = 60_000,
        count: int = 4,
    ) -> list[QueuedMessage]:
        """Reclaim unacknowledged pending indexing stream messages."""
        return await self._claim_stream_pending(
            stream_key=STREAM_KEY,
            group_name=CONSUMER_GROUP,
            consumer_name=consumer_name,
            min_idle_ms=min_idle_ms,
            count=count,
        )

    async def claim_pending_embedding_jobs(
        self,
        *,
        consumer_name: str,
        min_idle_ms: int = 60_000,
        count: int = 4,
    ) -> list[QueuedMessage]:
        """Reclaim unacknowledged pending embedding stream messages."""
        return await self._claim_stream_pending(
            stream_key=EMBEDDING_STREAM_KEY,
            group_name=EMBEDDING_CONSUMER_GROUP,
            consumer_name=consumer_name,
            min_idle_ms=min_idle_ms,
            count=count,
        )

    async def _ack_and_delete(self, stream: str, group: str, message_id: str) -> None:
        # Each RepoLens stream has one consumer group. Delete only a message
        # acknowledged by that group, atomically, so pending and unread entries
        # are never removed and a crash cannot leave new acknowledged entries.
        await self._client.eval(
            """
            local acked = redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
            if acked == 1 then
                redis.call('XDEL', KEYS[1], ARGV[2])
            end
            return acked
            """,
            1,
            stream,
            group,
            message_id,
        )

    async def ack_job(self, message_id: str) -> None:
        """Acknowledge and remove a processed indexing stream message."""
        await self._ack_and_delete(STREAM_KEY, CONSUMER_GROUP, message_id)

    async def ack_embedding_job(self, message_id: str) -> None:
        """Acknowledge and remove a processed embedding stream message."""
        await self._ack_and_delete(EMBEDDING_STREAM_KEY, EMBEDDING_CONSUMER_GROUP, message_id)

    async def set_cancel_flag(self, job_id: uuid.UUID, *, ttl_seconds: int = 3600) -> None:
        """Publish a fast cancellation signal in Redis for running workers."""
        await self._client.set(f"{CANCEL_KEY_PREFIX}{job_id}", "1", ex=ttl_seconds)

    async def set_embedding_cancel_flag(
        self, job_id: uuid.UUID, *, ttl_seconds: int = 3600
    ) -> None:
        """Publish a fast cancellation signal in Redis for running embedding jobs."""
        await self._client.set(f"{EMBEDDING_CANCEL_KEY_PREFIX}{job_id}", "1", ex=ttl_seconds)

    async def is_cancel_requested(self, job_id: uuid.UUID) -> bool:
        """Check whether fast cancellation was flagged for an indexing job in Redis."""
        try:
            val = await self._client.get(f"{CANCEL_KEY_PREFIX}{job_id}")
            return str(val) == "1"
        except RedisError:
            return False

    async def is_embedding_cancel_requested(self, job_id: uuid.UUID) -> bool:
        """Check whether fast cancellation was flagged for an embedding job in Redis."""
        try:
            val = await self._client.get(f"{EMBEDDING_CANCEL_KEY_PREFIX}{job_id}")
            return str(val) == "1"
        except RedisError:
            return False

    async def clear_cancel_flag(self, job_id: uuid.UUID) -> None:
        """Clean up indexing cancellation flag after completion or cancellation."""
        with contextlib.suppress(RedisError):
            await self._client.delete(f"{CANCEL_KEY_PREFIX}{job_id}")

    async def clear_embedding_cancel_flag(self, job_id: uuid.UUID) -> None:
        """Clean up embedding cancellation flag after completion or cancellation."""
        with contextlib.suppress(RedisError):
            await self._client.delete(f"{EMBEDDING_CANCEL_KEY_PREFIX}{job_id}")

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
