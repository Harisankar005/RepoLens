"""Offline regressions for provider batching and attempt deadlines."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from repolens_api.ai.embeddings import (
    DeterministicTestEmbeddingProvider,
    EmbeddingBatchResponse,
    EmbeddingDocumentRequest,
)
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import BudgetExceededError, StaleAttemptError
from repolens_api.db.embedding_store import ChunkForEmbedding, reserve_embedding_provider_request
from repolens_api.worker import embedding_pipeline as module
from repolens_api.worker.pipeline import AttemptControl


@pytest.mark.asyncio
@pytest.mark.parametrize("expire", [False, True])
async def test_embedding_batches_and_late_response(
    monkeypatch: pytest.MonkeyPatch, expire: bool
) -> None:
    job_id, repo_id, snap_id, token = (uuid.uuid4() for _ in range(4))
    control = AttemptControl(job_id, token, time.monotonic() + 60, threading.Event())
    calls: list[int] = []

    class Provider(DeterministicTestEmbeddingProvider):
        async def embed_documents(
            self, items: Sequence[EmbeddingDocumentRequest]
        ) -> EmbeddingBatchResponse:
            calls.append(len(items))
            result = await super().embed_documents(items)
            if expire:
                control.deadline_monotonic = time.monotonic() - 1
            return result

    provider = Provider(max_batch_size=20)
    job = MagicMock(
        repository_id=repo_id,
        snapshot_id=snap_id,
        model_name=provider.model_name,
        dimensions=provider.dimensions,
        config_version=provider.config_version,
        embedded_chunks=0,
        provider_requests=0,
        total_tokens=0,
    )
    chunks = [
        ChunkForEmbedding(
            uuid.uuid4(),
            snap_id,
            repo_id,
            f"file{i}.py",
            "python",
            "function",
            f"func{i}",
            1,
            1,
            f"def func{i}(): return {i}",
        )
        for i in range(33)
    ]
    persist = MagicMock(return_value=0)
    complete = MagicMock()
    failed = MagicMock(return_value="retry_scheduled")
    monkeypatch.setattr(module, "get_embedding_job", lambda *_: job)
    reservation = MagicMock(side_effect=[1, 2])
    monkeypatch.setattr(module, "reserve_embedding_provider_request", reservation)
    monkeypatch.setattr(
        module, "list_unembedded_chunks_for_snapshot", lambda *_, **__: (33, chunks)
    )
    monkeypatch.setattr(module, "lookup_cached_embeddings_by_hash", lambda *_, **__: {})
    monkeypatch.setattr(module, "update_embedding_job_progress", lambda *_, **__: False)
    monkeypatch.setattr(module, "persist_chunk_embeddings_batch", persist)
    monkeypatch.setattr(module, "mark_embedding_job_completed", complete)
    monkeypatch.setattr(module, "mark_embedding_job_failed_or_retry", failed)
    db = MagicMock()

    async def run(fn: Callable[..., Any]) -> Any:
        return fn(MagicMock())

    db.run_in_session = AsyncMock(side_effect=run)
    pipeline = module.EmbeddingPipeline(
        settings=Settings(_env_file=None, embedding_max_requests_per_job=2),
        db=db,
        provider_factory=lambda _: provider,
    )
    result = await pipeline.execute_claimed_job(
        job_id, attempt_token=token, attempt_control=control
    )
    if expire:
        assert result.error_code == "embedding_job_timeout"
        assert result.final_status == "retry_scheduled"
        persist.assert_not_called()
        complete.assert_not_called()
    else:
        assert result.final_status == "completed"
        assert calls == [20, 13]
        assert result.provider_requests == 2
        assert reservation.call_count == 2
        assert persist.call_count == 2
        complete.assert_called_once()


def test_request_reservations_survive_retry_and_reject_stale_attempt() -> None:
    job_id, token, next_token = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job = MagicMock(
        status="running", attempt_token=token, cancel_requested=False, provider_requests=0
    )
    session = MagicMock()
    session.scalar.return_value = job
    assert (
        reserve_embedding_provider_request(
            session, job_id=job_id, attempt_token=token, max_requests=2
        )
        == 1
    )
    job.attempt_token = next_token
    with pytest.raises(StaleAttemptError):
        reserve_embedding_provider_request(
            session, job_id=job_id, attempt_token=token, max_requests=2
        )
    assert (
        reserve_embedding_provider_request(
            session, job_id=job_id, attempt_token=next_token, max_requests=2
        )
        == 2
    )
    with pytest.raises(BudgetExceededError):
        reserve_embedding_provider_request(
            session, job_id=job_id, attempt_token=next_token, max_requests=2
        )
    assert job.provider_requests == 2
    assert session.flush.call_count == 2
