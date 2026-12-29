"""Resilient Redis-backed worker runner with concurrency bounds, recovery, and reconciliation."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import timedelta

from redis.exceptions import RedisError

from repolens_api.core.config import Settings
from repolens_api.db.base import utcnow
from repolens_api.db.repository_store import (
    claim_job,
    list_due_queued_jobs,
    recover_stale_jobs,
)
from repolens_api.db.session import Database
from repolens_api.worker.pipeline import CloneStrategy, IndexingPipeline
from repolens_api.worker.queue import QueuedMessage, RedisJobQueue

logger = logging.getLogger(__name__)


def default_worker_id() -> str:
    """Build a deterministic-prefix unique identifier for a worker process instance."""
    host = socket.gethostname()[:32]
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


class IndexingWorkerRunner:
    """Manages Redis Stream consumption, bounded concurrency, heartbeats, and DB reconciliation."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        queue: RedisJobQueue,
        clone_strategy: CloneStrategy | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._queue = queue
        self.worker_id = settings.worker_id or default_worker_id()
        self._semaphore = asyncio.Semaphore(settings.worker_concurrency)
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._stop_event = asyncio.Event()
        self._cancelled_jobs_cache: set[uuid.UUID] = set()
        self._pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            redis_cancel_check=lambda jid: jid in self._cancelled_jobs_cache,
            clone_strategy=clone_strategy,
        )

    def request_stop(self) -> None:
        """Signal the worker loop to stop accepting new jobs and drain active ones."""
        self._stop_event.set()

    async def run_once_maintenance(self) -> None:
        """Perform one pass of stale-job recovery, DB-to-Redis reconciliation, and heartbeat."""
        stale_before = utcnow() - timedelta(seconds=self._settings.worker_stale_job_timeout_seconds)
        recovered = await self._db.run_in_session(
            lambda session: recover_stale_jobs(
                session,
                stale_before=stale_before,
                backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
            )
        )
        for job_id, outcome in recovered:
            logger.warning(
                "Recovered stale indexing job",
                extra={"job_id": str(job_id), "outcome": outcome},
            )
            if outcome == "queued":
                await self._queue.clear_dispatch_guard(job_id)

        now = utcnow()
        stale_queued_before = now - timedelta(
            seconds=max(5.0, self._settings.worker_reconcile_interval_seconds)
        )
        due_job_ids = await self._db.run_in_session(
            lambda session: list_due_queued_jobs(
                session,
                now=now,
                stale_queued_before=stale_queued_before,
            )
        )
        for job_id in due_job_ids:
            try:
                await self._queue.enqueue_job(job_id, dedup_ttl_seconds=20)
            except RedisError:
                logger.warning(
                    "Failed to re-enqueue due job to Redis during reconciliation",
                    extra={"job_id": str(job_id)},
                )

        try:
            await self._queue.publish_worker_heartbeat(
                worker_id=self.worker_id,
                active_jobs=len(self._active_tasks),
                concurrency=self._settings.worker_concurrency,
                ttl_seconds=max(30, int(self._settings.worker_heartbeat_interval_seconds * 3)),
            )
        except RedisError:
            logger.warning("Failed to publish worker heartbeat to Redis")

    async def process_one_message(self, msg: QueuedMessage) -> None:
        """Claim and execute a single Redis Stream message idempotently."""
        try:
            claimed = await self._db.run_in_session(
                lambda session: claim_job(session, job_id=msg.job_id, worker_id=self.worker_id)
            )
            if claimed is None:
                await self._queue.ack_job(msg.message_id)
                return

            cancel_watcher = asyncio.create_task(self._watch_redis_cancel(msg.job_id))
            try:
                result = await self._pipeline.execute_claimed_job(msg.job_id)
                logger.info(
                    "Finished indexing job attempt",
                    extra={
                        "job_id": str(msg.job_id),
                        "final_status": result.final_status,
                        "snapshot_id": str(result.snapshot_id) if result.snapshot_id else None,
                        "error_code": result.error_code,
                    },
                )
            finally:
                cancel_watcher.cancel()
                await asyncio.gather(cancel_watcher, return_exceptions=True)
                self._cancelled_jobs_cache.discard(msg.job_id)
                await self._queue.clear_cancel_flag(msg.job_id)
                await self._queue.ack_job(msg.message_id)
        finally:
            self._semaphore.release()

    async def _watch_redis_cancel(self, job_id: uuid.UUID) -> None:
        """Poll Redis cancel flag periodically while a job runs."""
        while True:
            if await self._queue.is_cancel_requested(job_id):
                self._cancelled_jobs_cache.add(job_id)
                return
            await asyncio.sleep(0.5)

    async def run_forever(self) -> None:
        """Main worker loop until stop is requested."""
        await self._queue.ensure_consumer_group()
        logger.info(
            "RepoLens indexing worker started",
            extra={
                "worker_id": self.worker_id,
                "concurrency": self._settings.worker_concurrency,
                "postgres_target": self._settings.database_target_label(),
                "redis_target": self._settings.redis_target_label(),
            },
        )

        last_maintenance = 0.0
        while not self._stop_event.is_set():
            now_mono = asyncio.get_running_loop().time()
            if now_mono - last_maintenance >= self._settings.worker_heartbeat_interval_seconds:
                try:
                    await self.run_once_maintenance()
                except Exception:
                    logger.exception("Worker maintenance pass failed")
                last_maintenance = now_mono

            await self._semaphore.acquire()
            if self._stop_event.is_set():
                self._semaphore.release()
                break

            try:
                messages = await self._queue.claim_pending_jobs(
                    consumer_name=self.worker_id,
                    min_idle_ms=int(self._settings.worker_stale_job_timeout_seconds * 1000),
                    count=1,
                )
                if not messages:
                    messages = await self._queue.read_jobs(
                        consumer_name=self.worker_id,
                        count=1,
                        block_ms=int(self._settings.worker_poll_interval_seconds * 1000),
                    )
            except RedisError:
                self._semaphore.release()
                logger.warning("Redis poll error in worker loop; backing off")
                await asyncio.sleep(1.0)
                continue
            except Exception:
                self._semaphore.release()
                logger.exception("Unexpected error polling Redis stream")
                await asyncio.sleep(1.0)
                continue

            if not messages:
                self._semaphore.release()
                continue

            task = asyncio.create_task(self.process_one_message(messages[0]))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)

        if self._active_tasks:
            logger.info(
                "Draining active indexing tasks before shutdown",
                extra={"active_count": len(self._active_tasks)},
            )
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
        logger.info("RepoLens indexing worker stopped", extra={"worker_id": self.worker_id})
