"""Live PostgreSQL + Redis integration tests for Phase 2 indexing pipeline."""

from __future__ import annotations

import os
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ConflictError
from repolens_api.db.base import utcnow
from repolens_api.db.models import Snapshot
from repolens_api.db.repository_store import (
    claim_job,
    create_indexing_job,
    get_job,
    get_repository,
    list_snapshot_files,
    list_snapshot_symbols,
    recover_stale_jobs,
    request_job_cancellation,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.ingestion import GitCloneError, GitCloner
from repolens_api.worker import IndexingPipeline, IndexingWorkerRunner, RedisJobQueue

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with running Postgres and Redis to execute.",
    ),
]


def _create_polyglot_fixture_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@repolens.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RepoLens CI"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "app.py").write_text(
        'def greet(name: str) -> str:\n    """Return greeting."""\n    return f"hi {name}"\n',
        encoding="utf-8",
    )
    (repo_dir / "web.ts").write_text(
        "export interface Config { port: number }\n"
        "export function start(c: Config) { return c.port; }\n",
        encoding="utf-8",
    )
    (repo_dir / "main.go").write_text(
        'package main\nfunc Health() string { return "ok" }\n',
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text("# Sample Polyglot Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial fixture commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_test_settings(tmp_ws: Path) -> Settings:
    base = Settings()
    return Settings(
        _env_file=None,
        database_url=base.database_url,
        redis_url=base.redis_url,
        temp_workspace_dir=str(tmp_ws),
        worker_reconcile_interval_seconds=1.1,
        worker_stale_job_timeout_seconds=15.0,
        job_retry_backoff_base_seconds=0.5,
    )


@pytest.mark.asyncio
async def test_alembic_migration_and_end_to_end_pipeline_persistence(tmp_path: Path) -> None:
    alembic_cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    alembic_cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[2] / "alembic")
    )
    command.upgrade(alembic_cfg, "head")

    fixture_dir = tmp_path / "fixture"
    expected_sha = _create_polyglot_fixture_repo(fixture_dir)
    ws_root = tmp_path / "workspaces"
    settings = _make_test_settings(ws_root)
    db = Database(settings.sqlalchemy_database_url())
    queue = RedisJobQueue(settings.redis_url.get_secret_value())
    cloner = GitCloner()

    repo_slug = f"int-test-{uuid.uuid4().hex[:8]}"
    repo_id: uuid.UUID | None = None
    try:

        def _setup(session):  # type: ignore[no-untyped-def]
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-test/{repo_slug}",
                owner="repolens-test",
                name=repo_slug,
            )
            job = create_indexing_job(
                session,
                repository_id=repo.id,
                requested_ref="main",
                max_attempts=3,
            )
            return repo.id, job.id

        repo_id, job_id = await db.run_in_session(_setup)

        # Duplicate active job protection
        with pytest.raises(ConflictError):
            await db.run_in_session(
                lambda s: create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=3
                )
            )

        # Dispatch via Redis and claim atomically
        await queue.ensure_consumer_group()
        await queue.enqueue_job(job_id)

        claimed = await db.run_in_session(
            lambda s: claim_job(s, job_id=job_id, worker_id="int-worker-1")
        )
        assert claimed is not None
        assert claimed.status == "running"

        pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _repo, ws, ref, cancel: cloner.clone_local_fixture(
                fixture_dir, ws, branch_or_ref=ref, cancel_check=cancel
            ),
        )
        result = await pipeline.execute_claimed_job(job_id)
        assert result.final_status == "completed"
        assert result.snapshot_id is not None

        # Verify persisted repository, snapshot, files, symbols, and workspace cleanup
        assert not ws_root.exists() or list(ws_root.iterdir()) == []

        def _verify(session):  # type: ignore[no-untyped-def]
            assert result.snapshot_id is not None
            repo = get_repository(session, repo_id)
            assert repo is not None
            assert repo.latest_snapshot_id == result.snapshot_id
            assert repo.latest_snapshot is not None
            assert repo.latest_snapshot.commit_sha == expected_sha
            assert repo.latest_snapshot.file_count == 4
            assert repo.latest_snapshot.symbol_count >= 4

            files, file_total = list_snapshot_files(session, snapshot_id=result.snapshot_id)
            assert file_total == 4
            assert {f.language for f in files} == {"python", "typescript", "go", "markdown"}

            symbols, sym_total = list_snapshot_symbols(session, snapshot_id=result.snapshot_id)
            assert sym_total >= 4
            assert any(sym.name == "greet" for sym, _p, _l in symbols)
            return result.snapshot_id

        snap_id = await db.run_in_session(_verify)

        # Completed snapshots must remain immutable at the database level
        with pytest.raises(DatabaseError), db.session_scope() as session:
            session.execute(
                text("UPDATE snapshots SET file_count = 999 WHERE id = :sid"),
                {"sid": snap_id},
            )

        # Subsequent failed reindex preserves the previous completed snapshot
        job2_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=2
                ).id
            )
        )
        await db.run_in_session(lambda s: claim_job(s, job_id=job2_id, worker_id="int-worker-1"))

        def _failing_clone(*_args: object) -> None:
            raise GitCloneError(
                "Repository not found",
                code="repository_or_ref_not_found",
                retryable=False,
            )

        failing_pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=_failing_clone,  # type: ignore[arg-type]
        )
        fail_result = await failing_pipeline.execute_claimed_job(job2_id)
        assert fail_result.final_status == "failed"

        preserved_repo = await db.run_in_session(lambda s: get_repository(s, repo_id))
        assert preserved_repo is not None
        assert preserved_repo.latest_snapshot_id == snap_id
    finally:
        if repo_id is not None:
            with db.session_scope() as session:
                session.execute(
                    text("DELETE FROM repositories WHERE id = :rid"),
                    {"rid": repo_id},
                )
        await queue.aclose()
        db.dispose()


@pytest.mark.asyncio
async def test_retry_stale_recovery_reconciliation_and_cancellation(tmp_path: Path) -> None:
    fixture_dir = tmp_path / "fixture2"
    _create_polyglot_fixture_repo(fixture_dir)
    ws_root = tmp_path / "ws2"
    settings = _make_test_settings(ws_root)
    db = Database(settings.sqlalchemy_database_url())
    queue = RedisJobQueue(settings.redis_url.get_secret_value())
    cloner = GitCloner()

    repo_slug = f"int-recover-{uuid.uuid4().hex[:8]}"
    repo_id: uuid.UUID | None = None
    try:
        repo_id = await db.run_in_session(
            lambda s: (
                upsert_repository(
                    s,
                    canonical_url=f"https://github.com/repolens-test/{repo_slug}",
                    owner="repolens-test",
                    name=repo_slug,
                ).id
            )
        )

        # 1. Retryable failure -> backoff -> second attempt succeeds
        job_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=3
                ).id
            )
        )
        await db.run_in_session(lambda s: claim_job(s, job_id=job_id, worker_id="w-retry"))

        attempts = {"count": 0}

        def _flaky_clone(repo, ws, ref, cancel):  # type: ignore[no-untyped-def]
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise GitCloneError(
                    "Transient network reset", code="git_clone_failed", retryable=True
                )
            return cloner.clone_local_fixture(
                fixture_dir, ws, branch_or_ref=ref, cancel_check=cancel
            )

        pipeline = IndexingPipeline(settings=settings, db=db, clone_strategy=_flaky_clone)
        res1 = await pipeline.execute_claimed_job(job_id)
        assert res1.final_status == "queued"

        # Fast-forward next_retry_at and verify DB-to-Redis reconciliation dispatches it
        with db.session_scope() as session:
            session.execute(
                text("UPDATE indexing_jobs SET next_retry_at = :ts WHERE id = :jid"),
                {"ts": utcnow() - timedelta(seconds=1), "jid": job_id},
            )

        await queue.ensure_consumer_group()
        runner = IndexingWorkerRunner(
            settings=settings, db=db, queue=queue, clone_strategy=_flaky_clone
        )
        await runner.run_once_maintenance()

        # Re-claim and finish attempt 2
        claimed2 = await db.run_in_session(
            lambda s: claim_job(s, job_id=job_id, worker_id="w-retry")
        )
        assert claimed2 is not None
        assert claimed2.attempt_count == 2
        res2 = await pipeline.execute_claimed_job(job_id)
        assert res2.final_status == "completed"

        # 2. Stale-job recovery when worker crashes mid-run with an incomplete snapshot
        job_stale_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=2
                ).id
            )
        )
        with db.session_scope() as session:
            claimed_stale = claim_job(session, job_id=job_stale_id, worker_id="dead-worker")
            assert claimed_stale is not None
            partial_snap = Snapshot(
                repository_id=repo_id,
                commit_sha="0" * 40,
                branch_or_ref="main",
                status="indexing",
                parser_config_version="ts-0.24-v1",
                chunk_config={},
                started_at=utcnow(),
                created_at=utcnow(),
            )
            session.add(partial_snap)
            session.flush()
            claimed_stale.snapshot_id = partial_snap.id
            claimed_stale.heartbeat_at = utcnow() - timedelta(minutes=10)
            partial_snap_id = partial_snap.id

        recovered = await db.run_in_session(
            lambda s: recover_stale_jobs(
                s,
                stale_before=utcnow() - timedelta(seconds=15),
                backoff_base_seconds=0.5,
            )
        )
        assert any(jid == job_stale_id and out == "queued" for jid, out in recovered)

        with db.session_scope() as session:
            snap_row = session.get(Snapshot, partial_snap_id)
            assert snap_row is not None
            assert snap_row.status == "failed"

        # 3. Cancellation on queued job transitions immediately to cancelled
        cancelled = await db.run_in_session(
            lambda s: request_job_cancellation(s, job_id=job_stale_id)
        )
        assert cancelled.status == "cancelled"
        reloaded = await db.run_in_session(lambda s: get_job(s, job_stale_id))
        assert reloaded is not None
        assert reloaded.status == "cancelled"
    finally:
        if repo_id is not None:
            with db.session_scope() as session:
                session.execute(
                    text("DELETE FROM repositories WHERE id = :rid"),
                    {"rid": repo_id},
                )
        await queue.aclose()
        db.dispose()
