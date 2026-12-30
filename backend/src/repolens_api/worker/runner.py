"""Resilient Redis-backed worker runner with independent maintenance, recovery, and fencing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from datetime import timedelta

from redis.exceptions import RedisError

from repolens_api.ai.embeddings import EmbeddingProvider
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import StaleAttemptError
from repolens_api.db.base import utcnow
from repolens_api.db.embedding_store import (
    claim_embedding_job,
    create_embedding_job,
    get_snapshot_embedding_state,
    heartbeat_embedding_job,
    list_due_queued_embedding_jobs,
    recover_stale_embedding_jobs,
)
from repolens_api.db.repository_store import (
    claim_job,
    get_job,
    get_queued_job_for_repository,
    heartbeat_job,
    list_due_queued_jobs,
    recover_stale_jobs,
)
from repolens_api.db.session import Database
from repolens_api.worker.embedding_pipeline import EmbeddingPipeline
from repolens_api.worker.pipeline import AttemptControl, CloneStrategy, IndexingPipeline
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
        embedding_provider_factory: Callable[[Settings], EmbeddingProvider] | None = None,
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
        self._embedding_cancelled_cache: set[uuid.UUID] = set()
        self._embedding_pipeline = EmbeddingPipeline(
            settings=settings,
            db=db,
            redis_cancel_check=lambda jid: jid in self._embedding_cancelled_cache,
            provider_factory=embedding_provider_factory,
        )

    def request_stop(self) -> None:
        """Signal the worker loops to stop accepting new jobs and drain active ones."""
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
                with contextlib.suppress(RedisError):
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

        recovered_emb = await self._db.run_in_session(
            lambda session: recover_stale_embedding_jobs(
                session,
                stale_before=stale_before,
                backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
            )
        )
        for job_id, outcome in recovered_emb:
            logger.warning(
                "Recovered stale embedding job",
                extra={"job_id": str(job_id), "outcome": outcome},
            )
            if outcome == "queued":
                with contextlib.suppress(RedisError):
                    await self._queue.clear_embedding_dispatch_guard(job_id)

        due_emb_ids = await self._db.run_in_session(
            lambda session: list_due_queued_embedding_jobs(
                session,
                now=now,
                stale_queued_before=stale_queued_before,
            )
        )
        for job_id in due_emb_ids:
            try:
                await self._queue.enqueue_embedding_job(job_id, dedup_ttl_seconds=20)
            except RedisError:
                logger.warning(
                    "Failed to re-enqueue due embedding job to Redis during reconciliation",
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
        """Claim and execute a single Redis Stream message with attempt-token fencing."""
        try:
            claimed = await self._db.run_in_session(
                lambda session: claim_job(session, job_id=msg.job_id, worker_id=self.worker_id)
            )
            if claimed is None or claimed.attempt_token is None:
                await self._queue.ack_job(msg.message_id)
                return

            attempt_token = claimed.attempt_token
            control = AttemptControl(
                job_id=msg.job_id,
                attempt_token=attempt_token,
                deadline_monotonic=time.monotonic() + self._settings.job_timeout_seconds,
                abort_event=threading.Event(),
            )

            watcher_task = asyncio.create_task(
                self._watch_job_heartbeat_and_cancel(control),
                name=f"job-watch-{msg.job_id}",
            )
            try:
                result = await self._pipeline.execute_claimed_job(
                    msg.job_id,
                    attempt_token=attempt_token,
                    attempt_control=control,
                )
                logger.info(
                    "Finished indexing job attempt",
                    extra={
                        "job_id": str(msg.job_id),
                        "attempt_token": str(attempt_token),
                        "final_status": result.final_status,
                        "indexing_mode": result.indexing_mode,
                        "snapshot_id": str(result.snapshot_id) if result.snapshot_id else None,
                        "error_code": result.error_code,
                    },
                )
                if (
                    result.final_status == "completed"
                    and result.snapshot_id is not None
                    and result.base_snapshot_id is not None
                    and result.snapshot_id != result.base_snapshot_id
                    and self._settings.auto_embed_on_incremental
                    and (
                        self._settings.embedding_provider == "deterministic_test"
                        or self._settings.has_gemini_key()
                    )
                ):
                    await self._maybe_enqueue_incremental_embedding(
                        job_id=msg.job_id,
                        new_snapshot_id=result.snapshot_id,
                        base_snapshot_id=result.base_snapshot_id,
                    )
            finally:
                watcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher_task
                self._cancelled_jobs_cache.discard(msg.job_id)
                await self._queue.clear_cancel_flag(msg.job_id)
                await self._queue.ack_job(msg.message_id)
                await self._wake_deferred_queued_job(finished_job_id=msg.job_id)
        finally:
            self._semaphore.release()

    async def _wake_deferred_queued_job(self, *, finished_job_id: uuid.UUID) -> None:
        """Clear dispatch guard on any queued sibling job waiting behind the finished run."""
        try:

            def _find_queued(session):  # type: ignore[no-untyped-def]
                finished = get_job(session, finished_job_id)
                if finished is None:
                    return None
                queued = get_queued_job_for_repository(session, finished.repository_id)
                return queued.id if queued is not None else None

            queued_id = await self._db.run_in_session(_find_queued)
            if queued_id is not None:
                with contextlib.suppress(RedisError):
                    await self._queue.clear_dispatch_guard(queued_id)
        except Exception:
            logger.debug(
                "Unable to check deferred queued sibling job",
                extra={"finished_job_id": str(finished_job_id)},
            )

    async def _maybe_enqueue_incremental_embedding(
        self,
        *,
        job_id: uuid.UUID,
        new_snapshot_id: uuid.UUID,
        base_snapshot_id: uuid.UUID,
    ) -> None:
        """Auto-queue an incremental embedding job when the base snapshot had embeddings."""
        try:

            def _plan(session):  # type: ignore[no-untyped-def]
                base_state = get_snapshot_embedding_state(
                    session,
                    snapshot_id=base_snapshot_id,
                    model_name=self._settings.embedding_model,
                    dimensions=self._settings.embedding_dimensions,
                    config_version=self._settings.embedding_config_version,
                )
                if base_state is None or base_state.status not in {
                    "ready",
                    "partial",
                    "in_progress",
                }:
                    return None
                job_row = get_job(session, job_id)
                if job_row is None:
                    return None
                emb_job = create_embedding_job(
                    session,
                    repository_id=job_row.repository_id,
                    snapshot_id=new_snapshot_id,
                    model_name=self._settings.embedding_model,
                    dimensions=self._settings.embedding_dimensions,
                    config_version=self._settings.embedding_config_version,
                    max_attempts=self._settings.job_max_attempts,
                )
                return emb_job.id

            emb_job_id = await self._db.run_in_session(_plan)
            if emb_job_id is not None:
                await self._queue.enqueue_embedding_job(emb_job_id)
                logger.info(
                    "Queued incremental embedding update for new snapshot",
                    extra={
                        "indexing_job_id": str(job_id),
                        "embedding_job_id": str(emb_job_id),
                        "snapshot_id": str(new_snapshot_id),
                    },
                )
        except Exception:
            logger.warning(
                "Unable to auto-queue incremental embedding job",
                extra={"indexing_job_id": str(job_id), "snapshot_id": str(new_snapshot_id)},
            )

    async def process_one_embedding_message(self, msg: QueuedMessage) -> None:
        """Claim and execute a single Redis Stream embedding job with attempt-token fencing."""
        try:
            claimed = await self._db.run_in_session(
                lambda session: claim_embedding_job(
                    session, job_id=msg.job_id, worker_id=self.worker_id
                )
            )
            if claimed is None or claimed.attempt_token is None:
                await self._queue.ack_embedding_job(msg.message_id)
                return

            attempt_token = claimed.attempt_token
            control = AttemptControl(
                job_id=msg.job_id,
                attempt_token=attempt_token,
                deadline_monotonic=time.monotonic() + self._settings.job_timeout_seconds,
                abort_event=threading.Event(),
            )

            watcher_task = asyncio.create_task(
                self._watch_embedding_heartbeat_and_cancel(control),
                name=f"emb-watch-{msg.job_id}",
            )
            try:
                result = await self._embedding_pipeline.execute_claimed_job(
                    msg.job_id,
                    attempt_token=attempt_token,
                    attempt_control=control,
                )
                logger.info(
                    "Finished embedding job attempt",
                    extra={
                        "job_id": str(msg.job_id),
                        "attempt_token": str(attempt_token),
                        "final_status": result.final_status,
                        "embedded_chunks": result.embedded_chunks,
                        "cache_hits": result.cache_hits,
                        "provider_requests": result.provider_requests,
                        "error_code": result.error_code,
                    },
                )
            finally:
                watcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher_task
                self._embedding_cancelled_cache.discard(msg.job_id)
                await self._queue.clear_embedding_cancel_flag(msg.job_id)
                await self._queue.ack_embedding_job(msg.message_id)
        finally:
            self._semaphore.release()

    async def _watch_embedding_heartbeat_and_cancel(self, control: AttemptControl) -> None:
        """Keep DB heartbeat fresh during embedding batches and propagate cancel signals."""
        hb_interval = max(1.0, self._settings.worker_heartbeat_interval_seconds)
        last_hb = time.monotonic()
        while not self._stop_event.is_set():
            if await self._queue.is_embedding_cancel_requested(control.job_id):
                self._embedding_cancelled_cache.add(control.job_id)
                control.signal_abort("cancelled")
                return

            now_mono = time.monotonic()
            if now_mono - last_hb >= hb_interval:
                try:
                    cancelled = await self._db.run_in_session(
                        lambda session: heartbeat_embedding_job(
                            session,
                            job_id=control.job_id,
                            attempt_token=control.attempt_token,
                        )
                    )
                    last_hb = now_mono
                    if cancelled:
                        self._embedding_cancelled_cache.add(control.job_id)
                        control.signal_abort("cancelled")
                        return
                except StaleAttemptError:
                    control.signal_abort("stale")
                    return
                except Exception:
                    logger.warning(
                        "Periodic DB embedding job heartbeat failed",
                        extra={"job_id": str(control.job_id)},
                    )

            await asyncio.sleep(0.5)

    async def _watch_job_heartbeat_and_cancel(self, control: AttemptControl) -> None:
        """Keep DB heartbeat fresh during long stages and propagate cancel/ownership signals."""
        hb_interval = max(1.0, self._settings.worker_heartbeat_interval_seconds)
        last_hb = time.monotonic()
        while not self._stop_event.is_set():
            if await self._queue.is_cancel_requested(control.job_id):
                self._cancelled_jobs_cache.add(control.job_id)
                control.signal_abort("cancelled")
                return

            now_mono = time.monotonic()
            if now_mono - last_hb >= hb_interval:
                try:
                    cancelled = await self._db.run_in_session(
                        lambda session: heartbeat_job(
                            session,
                            job_id=control.job_id,
                            attempt_token=control.attempt_token,
                        )
                    )
                    last_hb = now_mono
                    if cancelled:
                        self._cancelled_jobs_cache.add(control.job_id)
                        control.signal_abort("cancelled")
                        return
                except StaleAttemptError:
                    control.signal_abort("stale")
                    return
                except Exception:
                    logger.warning(
                        "Periodic DB job heartbeat failed",
                        extra={"job_id": str(control.job_id)},
                    )

            await asyncio.sleep(0.5)

    async def _maintenance_loop(self) -> None:
        """Run maintenance independently of execution slot availability."""
        interval = self._settings.worker_heartbeat_interval_seconds
        while not self._stop_event.is_set():
            try:
                await self.run_once_maintenance()
            except Exception:
                logger.exception("Worker maintenance pass failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    async def _consumer_loop(self) -> None:
        """Acquire bounded execution slots and dispatch Redis Stream messages."""
        while not self._stop_event.is_set():
            await self._semaphore.acquire()
            if self._stop_event.is_set():
                self._semaphore.release()
                break

            try:
                is_embedding = False
                messages = await self._queue.claim_pending_jobs(
                    consumer_name=self.worker_id,
                    min_idle_ms=int(self._settings.worker_stale_job_timeout_seconds * 1000),
                    count=1,
                )
                if not messages:
                    messages = await self._queue.claim_pending_embedding_jobs(
                        consumer_name=self.worker_id,
                        min_idle_ms=int(self._settings.worker_stale_job_timeout_seconds * 1000),
                        count=1,
                    )
                    is_embedding = bool(messages)
                if not messages:
                    messages = await self._queue.read_jobs(
                        consumer_name=self.worker_id,
                        count=1,
                        block_ms=int(self._settings.worker_poll_interval_seconds * 500),
                    )
                if not messages:
                    messages = await self._queue.read_embedding_jobs(
                        consumer_name=self.worker_id,
                        count=1,
                        block_ms=int(self._settings.worker_poll_interval_seconds * 500),
                    )
                    is_embedding = bool(messages)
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

            coro = (
                self.process_one_embedding_message(messages[0])
                if is_embedding
                else self.process_one_message(messages[0])
            )
            task = asyncio.create_task(
                coro,
                name=f"{'emb' if is_embedding else 'job'}-exec-{messages[0].job_id}",
            )
            self._active_tasks.add(task)
            task.add_done_callback(self._on_job_task_done)

    def _on_job_task_done(self, task: asyncio.Task[None]) -> None:
        self._active_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "Unhandled exception in indexing worker job task",
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

    async def run_forever(self) -> None:
        """Run independent maintenance and consumer loops until stop is requested."""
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

        maintenance_task = asyncio.create_task(
            self._maintenance_loop(),
            name="worker-maintenance",
        )
        consumer_task = asyncio.create_task(
            self._consumer_loop(),
            name="worker-consumer",
        )
        stop_wait_task = asyncio.create_task(
            self._stop_event.wait(),
            name="worker-stop-wait",
        )

        try:
            done, _pending = await asyncio.wait(
                {maintenance_task, consumer_task, stop_wait_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for finished in done:
                if finished is not stop_wait_task and not finished.cancelled():
                    exc = finished.exception()
                    if exc is not None:
                        logger.error(
                            "Worker background loop exited unexpectedly",
                            extra={"loop": finished.get_name()},
                            exc_info=(type(exc), exc, exc.__traceback__),
                        )
            self.request_stop()

            for bg_task in (maintenance_task, consumer_task, stop_wait_task):
                if not bg_task.done():
                    try:
                        await asyncio.wait_for(bg_task, timeout=5.0)
                    except TimeoutError:
                        bg_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await bg_task
                elif not bg_task.cancelled():
                    _ = bg_task.exception()

            if self._active_tasks:
                logger.info(
                    "Draining active indexing tasks before shutdown",
                    extra={"active_count": len(self._active_tasks)},
                )
                results = await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
                        logger.error(
                            "Active indexing task raised during shutdown drain",
                            exc_info=(type(res), res, res.__traceback__),
                        )
        finally:
            logger.info("RepoLens indexing worker stopped", extra={"worker_id": self.worker_id})
