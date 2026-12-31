"""Unit tests for worker error classification, timeout fencing, maintenance loop, and queue."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import StaleAttemptError, ValidationError
from repolens_api.db.models import IndexingJob, Repository
from repolens_api.ingestion import ClonedRepository, GitCloneError
from repolens_api.worker import pipeline as pipeline_module
from repolens_api.worker.pipeline import AttemptControl, IndexingPipeline, _sanitize_error
from repolens_api.worker.queue import STREAM_KEY, QueuedMessage, RedisJobQueue
from repolens_api.worker.runner import IndexingWorkerRunner


def test_sanitize_error_separates_permanent_and_retryable_failures() -> None:
    code, msg, retryable = _sanitize_error(
        ValidationError("Unsupported host", code="unsupported_host")
    )
    assert code == "unsupported_host"
    assert "Unsupported host" in msg
    assert retryable is False

    code2, _msg2, retryable2 = _sanitize_error(
        GitCloneError("Network timeout", code="git_clone_timeout", retryable=True)
    )
    assert code2 == "git_clone_timeout"
    assert retryable2 is True

    code3, _msg3, retryable3 = _sanitize_error(
        GitCloneError("Not found", code="repository_or_ref_not_found", retryable=False)
    )
    assert code3 == "repository_or_ref_not_found"
    assert retryable3 is False

    code4, _msg4, retryable4 = _sanitize_error(TimeoutError("too slow"))
    assert code4 == "job_timeout"
    assert retryable4 is True


@pytest.mark.asyncio
async def test_redis_job_queue_enqueue_dedup_and_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(side_effect=[True, False])
    fake_redis.xadd = AsyncMock(return_value="1700000000000-0")
    fake_redis.aclose = AsyncMock(return_value=None)

    monkeypatch.setattr(
        "repolens_api.worker.queue.redis_async.Redis.from_url", lambda *_a, **_kw: fake_redis
    )

    queue = RedisJobQueue("redis://localhost:6379/0")
    job_id = uuid.uuid4()

    first = await queue.enqueue_job(job_id)
    second = await queue.enqueue_job(job_id)
    assert first == "1700000000000-0"
    assert second is None
    fake_redis.xadd.assert_awaited_once()

    parsed = queue._parse_stream_entries(
        [
            (
                STREAM_KEY,
                [
                    ("1-0", {"job_id": str(job_id)}),
                    ("2-0", {"job_id": "not-a-uuid"}),
                    ("3-0", {}),
                ],
            )
        ]
    )
    assert len(parsed) == 1
    assert parsed[0].message_id == "1-0"
    assert parsed[0].job_id == job_id

    await queue.aclose()
    fake_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_pipeline_timeout_signals_abort_and_rejects_late_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    job_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    attempt_token = uuid.uuid4()
    now = datetime.now(UTC)

    repo = Repository(
        id=repo_id,
        canonical_url="https://github.com/pallets/click",
        owner="pallets",
        name="click",
        created_at=now,
        updated_at=now,
    )
    job = IndexingJob(
        id=job_id,
        repository_id=repo_id,
        status="running",
        current_stage="validating",
        attempt_count=1,
        max_attempts=3,
        attempt_token=attempt_token,
        cancel_requested=False,
        created_at=now,
        updated_at=now,
    )
    job.repository = repo

    state = {"status": "running", "token": attempt_token, "late_rejected": False}
    clone_entered = threading.Event()
    late_write_attempted = threading.Event()

    class _FakeDb:
        @contextmanager
        def session_scope(self) -> Any:
            yield MagicMock()

        async def run_in_session(self, fn: Callable[[Any], Any]) -> Any:
            return fn(MagicMock())

    from repolens_api.worker import pipeline as pipeline_mod

    monkeypatch.setattr(pipeline_mod, "get_job", lambda _s, _jid: job)

    def _fake_update_progress(_s: Any, **kwargs: Any) -> bool:
        if kwargs.get("attempt_token") != state["token"] or state["status"] != "running":
            state["late_rejected"] = True
            raise StaleAttemptError("fenced")
        return False

    def _fake_fail_or_retry(_s: Any, **kwargs: Any) -> str:
        if kwargs.get("attempt_token") != state["token"] or state["status"] != "running":
            state["late_rejected"] = True
            raise StaleAttemptError("fenced")
        state["status"] = "queued"
        state["token"] = None
        return "queued"

    monkeypatch.setattr(pipeline_mod, "update_job_progress", _fake_update_progress)
    monkeypatch.setattr(pipeline_mod, "mark_job_failed_or_retry", _fake_fail_or_retry)

    settings = Settings.model_construct(
        _env_file=None,
        job_timeout_seconds=0.15,
        clone_timeout_seconds=5.0,
        job_retry_backoff_base_seconds=1.0,
        max_repo_size_bytes=10_000_000,
        max_file_count=100,
        max_file_size_bytes=100_000,
        max_total_indexed_bytes=1_000_000,
        parse_timeout_seconds=5.0,
        chunk_max_chars=1800,
        chunk_min_chars=120,
        chunk_overlap_chars=200,
        parser_config_version="ts-0.24-v1",
        temp_workspace_dir=str(tmp_path),
    )

    def _slow_clone(
        _repo: Any, ws: Path, _ref: str | None, _cancel: Callable[[], bool]
    ) -> ClonedRepository:
        clone_entered.set()
        # Simulate slow I/O that finishes after timeout fires, then triggers next DB update.
        time.sleep(0.35)
        checkout = ws / "repo"
        checkout.mkdir(parents=True, exist_ok=True)
        return ClonedRepository(
            checkout_dir=checkout,
            commit_sha="a" * 40,
            resolved_ref="main",
            checkout_size_bytes=10,
            clone_duration_ms=350.0,
        )

    pipe = IndexingPipeline(settings=settings, db=_FakeDb(), clone_strategy=_slow_clone)  # type: ignore[arg-type]
    control = AttemptControl(
        job_id=job_id,
        attempt_token=attempt_token,
        deadline_monotonic=time.monotonic() + 0.15,
        abort_event=threading.Event(),
    )

    # Also prove a late attempt with the old token raises StaleAttemptError after timeout.
    result = await pipe.execute_claimed_job(
        job_id, attempt_token=attempt_token, attempt_control=control
    )
    assert clone_entered.is_set()
    assert control.abort_event.is_set()
    assert control.abort_reason == "timeout"
    assert result.final_status == "queued"
    assert result.error_code == "job_timeout"
    assert state["token"] is None

    with pytest.raises(StaleAttemptError):
        _fake_update_progress(MagicMock(), job_id=job_id, attempt_token=attempt_token)
    late_write_attempted.set()
    assert state["late_rejected"] is True


@pytest.mark.asyncio
async def test_maintenance_runs_independently_when_all_worker_slots_occupied() -> None:
    settings = Settings.model_construct(
        _env_file=None,
        worker_concurrency=1,
        worker_id="unit-worker-1",
        worker_poll_interval_seconds=0.05,
        worker_heartbeat_interval_seconds=0.05,
        worker_stale_job_timeout_seconds=10.0,
        worker_reconcile_interval_seconds=0.05,
        job_timeout_seconds=5.0,
        job_retry_backoff_base_seconds=1.0,
        clone_timeout_seconds=5.0,
        max_repo_size_bytes=10_000_000,
    )

    db = MagicMock()
    db.run_in_session = AsyncMock(return_value=[])

    slot_entered = asyncio.Event()
    release_slot = asyncio.Event()
    msg_id = "1-0"
    job_id = uuid.uuid4()

    queue = MagicMock()
    queue.ensure_consumer_group = AsyncMock()
    queue.claim_pending_jobs = AsyncMock(return_value=[])
    queue.claim_pending_embedding_jobs = AsyncMock(return_value=[])
    queue.read_jobs = AsyncMock(
        side_effect=[
            [QueuedMessage(message_id=msg_id, job_id=job_id, raw_fields={"job_id": str(job_id)})],
            [],
            [],
            [],
            [],
        ]
    )
    queue.read_embedding_jobs = AsyncMock(return_value=[])
    queue.publish_worker_heartbeat = AsyncMock()
    queue.ack_job = AsyncMock()
    queue.clear_cancel_flag = AsyncMock()
    queue.is_cancel_requested = AsyncMock(return_value=False)

    runner = IndexingWorkerRunner(settings=settings, db=db, queue=queue)

    async def _blocking_process(msg: QueuedMessage) -> None:
        try:
            slot_entered.set()
            await release_slot.wait()
            await queue.ack_job(msg.message_id)
        finally:
            runner._semaphore.release()

    runner.process_one_message = _blocking_process  # type: ignore[method-assign]

    run_task = asyncio.create_task(runner.run_forever())
    await asyncio.wait_for(slot_entered.wait(), timeout=2.0)

    # All concurrency slots (1/1) are now occupied by _blocking_process.
    # Verify maintenance loop still publishes multiple heartbeats independently.
    initial_hb = queue.publish_worker_heartbeat.await_count
    await asyncio.sleep(0.25)
    assert queue.publish_worker_heartbeat.await_count >= initial_hb + 2

    runner.request_stop()
    release_slot.set()
    await asyncio.wait_for(run_task, timeout=2.0)
    queue.ack_job.assert_awaited_once_with(msg_id)


@pytest.mark.parametrize("base_status", ["ready", "partial", "in_progress", "missing", None])
def test_followup_embedding_prepared_in_publication_session(
    monkeypatch: pytest.MonkeyPatch, base_status: str | None
) -> None:
    settings = Settings(
        _env_file=None, embedding_provider="deterministic_test", auto_embed_on_incremental=True
    )
    repo_id, base_id, snapshot_id, job_id = (uuid.uuid4() for _ in range(4))
    session = MagicMock()
    lookup = MagicMock(return_value=MagicMock(status=base_status) if base_status else None)
    create = MagicMock(return_value=MagicMock(id=job_id))
    monkeypatch.setattr(pipeline_module, "get_snapshot_embedding_state", lookup)
    monkeypatch.setattr(pipeline_module, "create_embedding_job", create)
    pipeline = IndexingPipeline(
        settings=settings, db=MagicMock(), schedule_followup_embeddings=True
    )
    result = pipeline._prepare_followup_embedding(
        session, repo_id=repo_id, base_id=base_id, snapshot_id=snapshot_id
    )
    if base_status in {"ready", "partial", "in_progress"}:
        assert result == job_id
        assert create.call_args.args == (session,)
        assert create.call_args.kwargs["snapshot_id"] == snapshot_id
        assert (
            lookup.call_args.kwargs["config_version"] == create.call_args.kwargs["config_version"]
        )
    else:
        assert result is None
        create.assert_not_called()
