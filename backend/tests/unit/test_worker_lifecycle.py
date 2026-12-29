"""Unit tests for worker error classification, cancellation, and queue message parsing."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from repolens_api.core.exceptions import ValidationError
from repolens_api.ingestion import GitCloneError
from repolens_api.worker.pipeline import _sanitize_error
from repolens_api.worker.queue import STREAM_KEY, RedisJobQueue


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
