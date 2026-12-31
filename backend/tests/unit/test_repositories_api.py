"""Unit tests for Phase 2 repository and indexing job REST endpoints."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.api.routes import repositories as repo_routes
from repolens_api.core.exceptions import ConflictError, NotFoundError
from repolens_api.db.models import IndexingJob, Repository, Snapshot


def _make_fake_repo_and_job(
    *,
    repo_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    status: str = "queued",
) -> tuple[Repository, IndexingJob]:
    now = datetime.now(UTC)
    rid = repo_id or uuid.uuid4()
    jid = job_id or uuid.uuid4()
    repo = Repository(
        id=rid,
        canonical_url="https://github.com/pallets/flask",
        owner="pallets",
        name="flask",
        default_branch="main",
        latest_snapshot_id=None,
        created_at=now,
        updated_at=now,
    )
    repo.latest_snapshot = None
    job = IndexingJob(
        id=jid,
        repository_id=rid,
        snapshot_id=None,
        requested_ref="main",
        resolved_commit_sha=None,
        status=status,
        current_stage=status,
        attempt_count=0,
        max_attempts=3,
        cancel_requested=False,
        discovered_files=0,
        processed_files=0,
        produced_chunks=0,
        extracted_symbols=0,
        retryable=False,
        created_at=now,
        updated_at=now,
    )
    return repo, job


class _FakeDatabase:
    def __init__(self, handler: object) -> None:
        self._handler = handler

    async def run_in_session(self, fn: object) -> object:
        if callable(self._handler):
            return self._handler(fn)
        return self._handler


@pytest.mark.asyncio
async def test_submit_repository_rejects_unsafe_url_and_bad_ref(
    app: FastAPI,
    client: AsyncClient,
) -> None:
    fake_db = MagicMock()
    fake_queue = MagicMock()
    app.dependency_overrides[get_database] = lambda: fake_db
    app.dependency_overrides[get_job_queue] = lambda: fake_queue

    res_bad_url = await client.post(
        "/api/v1/repositories",
        json={"url": "file:///etc/passwd"},
    )
    assert res_bad_url.status_code == 422
    assert res_bad_url.json()["error"]["code"] == "unsupported_protocol"

    res_bad_ref = await client.post(
        "/api/v1/repositories",
        json={"url": "https://github.com/pallets/flask", "branch_or_ref": "--upload-pack=evil"},
    )
    assert res_bad_ref.status_code == 422
    assert res_bad_ref.json()["error"]["code"] == "invalid_git_ref"


@pytest.mark.asyncio
async def test_submit_repository_returns_202_and_handles_redis_reconcile_fallback(
    app: FastAPI,
    client: AsyncClient,
) -> None:
    repo, job = _make_fake_repo_and_job()

    class _Db:
        async def run_in_session(self, _fn: object) -> tuple[Repository, IndexingJob]:
            return repo, job

    fake_queue = MagicMock()
    fake_queue.ensure_consumer_group = AsyncMock(side_effect=RedisConnectionError("redis down"))
    fake_queue.enqueue_job = AsyncMock()

    app.dependency_overrides[get_database] = lambda: _Db()
    app.dependency_overrides[get_job_queue] = lambda: fake_queue

    res = await client.post(
        "/api/v1/repositories",
        json={"url": "https://github.com/Pallets/Flask.git", "branch_or_ref": "main"},
    )
    assert res.status_code == 202
    body = res.json()
    assert body["repository"]["canonical_url"] == "https://github.com/pallets/flask"
    assert body["job"]["id"] == str(job.id)
    assert body["job"]["status"] == "queued"
    assert body["queue_dispatched"] is False


@pytest.mark.asyncio
async def test_submit_repository_conflict_returns_409(
    app: FastAPI,
    client: AsyncClient,
) -> None:
    class _Db:
        async def run_in_session(self, _fn: object) -> None:
            raise ConflictError(
                "Already indexing",
                code="indexing_already_active",
                details={"active_job_id": "1234"},
            )

    app.dependency_overrides[get_database] = lambda: _Db()
    app.dependency_overrides[get_job_queue] = lambda: MagicMock()

    res = await client.post(
        "/api/v1/repositories",
        json={"url": "https://github.com/pallets/flask"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "indexing_already_active"


@pytest.mark.asyncio
async def test_get_repository_detail_and_cancel_job(
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, job = _make_fake_repo_and_job(status="running")
    snap = Snapshot(
        id=uuid.uuid4(),
        repository_id=repo.id,
        commit_sha="a" * 40,
        branch_or_ref="main",
        status="completed",
        parser_config_version="ts-0.24-v1",
        chunk_config={"max_chars": 1800},
        file_count=3,
        skipped_file_count=1,
        failed_file_count=0,
        chunk_count=8,
        symbol_count=5,
        total_source_bytes=1200,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    repo.latest_snapshot_id = snap.id
    repo.latest_snapshot = snap

    monkeypatch.setattr(repo_routes, "get_repository", lambda _s, _rid: repo)

    class _Db:
        async def run_in_session(self, fn: Callable[[Any], Any]) -> Any:
            session = MagicMock()
            session.scalar.return_value = snap
            return fn(session)

    fake_queue = MagicMock()
    fake_queue.set_cancel_flag = AsyncMock()

    app.dependency_overrides[get_database] = lambda: _Db()
    app.dependency_overrides[get_job_queue] = lambda: fake_queue

    # Patch store functions used by detail and cancel routes
    from repolens_api.api.routes import jobs as job_routes

    monkeypatch.setattr(repo_routes, "get_latest_job_for_repository", lambda _s, _rid: job)
    monkeypatch.setattr(repo_routes, "get_snapshot_language_distribution", lambda _s, **_kw: [])
    detail_res = await client.get(f"/api/v1/repositories/{repo.id}")
    assert detail_res.status_code == 200
    assert detail_res.json()["repository"]["latest_snapshot"]["commit_sha"] == "a" * 40

    cancelled_job = _make_fake_repo_and_job(repo_id=repo.id, job_id=job.id, status="running")[1]
    cancelled_job.cancel_requested = True
    monkeypatch.setattr(job_routes, "request_job_cancellation", lambda _s, **_kw: cancelled_job)
    cancel_res = await client.post(f"/api/v1/jobs/{job.id}/cancel")
    assert cancel_res.status_code == 200
    assert cancel_res.json()["cancel_requested"] is True
    fake_queue.set_cancel_flag.assert_awaited_once_with(job.id)

    monkeypatch.setattr(job_routes, "get_job", lambda _s, _jid: None)
    missing_res = await client.get(f"/api/v1/jobs/{uuid.uuid4()}")
    assert missing_res.status_code == 404
    assert missing_res.json()["error"]["code"] == "job_not_found"


@pytest.mark.asyncio
async def test_repository_not_found_returns_404(
    app: FastAPI,
    client: AsyncClient,
) -> None:
    class _Db:
        async def run_in_session(self, _fn: object) -> None:
            raise NotFoundError("Missing", code="repository_not_found")

    app.dependency_overrides[get_database] = lambda: _Db()
    res = await client.get(f"/api/v1/repositories/{uuid.uuid4()}/files")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "repository_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["files", "symbols"])
async def test_repository_resources_require_completed_owned_snapshot(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    repo, _ = _make_fake_repo_and_job()
    snap = Snapshot(id=uuid.uuid4(), repository_id=repo.id, status="completed")
    session = MagicMock()

    def resolve(stmt: Any) -> Snapshot | None:
        # Check both filters: a snapshot ID alone must never select a foreign row.
        params = set(stmt.compile().params.values())
        return snap if params == {repo.id, snap.id} else None

    session.scalar.side_effect = resolve
    monkeypatch.setattr(repo_routes, "get_repository", lambda *_: repo)
    rows = MagicMock(return_value=([], 0))
    monkeypatch.setattr(repo_routes, f"list_snapshot_{resource}", rows)
    app.dependency_overrides[get_database] = lambda: _FakeDatabase(lambda fn: fn(session))
    url = f"/api/v1/repositories/{repo.id}/{resource}"

    empty = await client.get(url)
    assert empty.status_code == 200
    assert empty.json()["snapshot_id"] is None
    rows.assert_not_called()

    foreign = await client.get(url, params={"snapshot_id": str(uuid.uuid4())})
    assert foreign.status_code == 404
    assert foreign.json()["error"]["code"] == "snapshot_not_found"
    rows.assert_not_called()

    snap.status = "building"
    unfinished = await client.get(url, params={"snapshot_id": str(snap.id)})
    assert unfinished.status_code == 409
    rows.assert_not_called()

    snap.status = "completed"
    repo.latest_snapshot_id = snap.id
    for params in ({}, {"snapshot_id": str(snap.id)}):
        good = await client.get(url, params=params)
        assert good.status_code == 200
        assert good.json()["snapshot_id"] == str(snap.id)
    assert rows.call_count == 2
