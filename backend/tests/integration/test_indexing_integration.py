"""Live PostgreSQL + Redis integration tests for Phase 2 indexing pipeline."""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ConflictError, StaleAttemptError
from repolens_api.db.base import utcnow
from repolens_api.db.models import Snapshot
from repolens_api.db.repository_store import (
    FilePersistInput,
    claim_job,
    create_indexing_job,
    get_job,
    get_repository,
    list_snapshot_files,
    list_snapshot_symbols,
    mark_job_failed_or_retry,
    publish_snapshot_and_complete_job,
    recover_stale_jobs,
    request_job_cancellation,
    update_job_progress,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.ingestion import CanonicalGitHubRepo, ClonedRepository, GitCloneError, GitCloner
from repolens_api.worker import (
    AttemptControl,
    IndexingPipeline,
    IndexingWorkerRunner,
    QueuedMessage,
    RedisJobQueue,
)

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
    alembic_cfg.set_main_option("version_path_separator", "os")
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
        assert claimed.attempt_token is not None

        pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _repo, ws, ref, cancel: cloner.clone_local_fixture(
                fixture_dir, ws, branch_or_ref=ref, cancel_check=cancel
            ),
        )
        result = await pipeline.execute_claimed_job(job_id, attempt_token=claimed.attempt_token)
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
        claimed2 = await db.run_in_session(
            lambda s: claim_job(s, job_id=job2_id, worker_id="int-worker-1")
        )
        assert claimed2 is not None and claimed2.attempt_token is not None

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
        fail_result = await failing_pipeline.execute_claimed_job(
            job2_id, attempt_token=claimed2.attempt_token
        )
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
async def test_attempt_fencing_stale_rejection_cancel_race_and_timeout_isolation(
    tmp_path: Path,
) -> None:
    """Verify two-attempt fencing, stale progress/snapshot rejection, cancel race, and timeout."""
    fixture_dir = tmp_path / "fixture_fence"
    commit_sha = _create_polyglot_fixture_repo(fixture_dir)
    ws_root = tmp_path / "ws_fence"
    settings = _make_test_settings(ws_root)
    db = Database(settings.sqlalchemy_database_url())
    queue = RedisJobQueue(settings.redis_url.get_secret_value())
    cloner = GitCloner()

    repo_slug = f"int-fence-{uuid.uuid4().hex[:8]}"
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

        # 1. Establish initial completed snapshot to verify preservation across races/failures.
        seed_job_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=3
                ).id
            )
        )
        seed_claim = await db.run_in_session(
            lambda s: claim_job(s, job_id=seed_job_id, worker_id="w-seed")
        )
        assert seed_claim is not None and seed_claim.attempt_token is not None
        seed_pipe = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _r, ws, ref, cancel: cloner.clone_local_fixture(
                fixture_dir, ws, branch_or_ref=ref, cancel_check=cancel
            ),
        )
        seed_res = await seed_pipe.execute_claimed_job(
            seed_job_id, attempt_token=seed_claim.attempt_token
        )
        assert seed_res.final_status == "completed"
        baseline_snap_id = seed_res.snapshot_id
        assert baseline_snap_id is not None

        # 2. Two attempts of the same job: stale attempt 1 cannot update progress or publish.
        fenced_job_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=3
                ).id
            )
        )
        claim1 = await db.run_in_session(
            lambda s: claim_job(s, job_id=fenced_job_id, worker_id="w-1")
        )
        assert claim1 is not None and claim1.attempt_token is not None
        token1 = claim1.attempt_token

        # Simulate stale heartbeat timeout -> recovery clears token1 and reschedules attempt 2.
        with db.session_scope() as session:
            session.execute(
                text("UPDATE indexing_jobs SET heartbeat_at = :ts WHERE id = :jid"),
                {"ts": utcnow() - timedelta(minutes=5), "jid": fenced_job_id},
            )
        recovered = await db.run_in_session(
            lambda s: recover_stale_jobs(
                s, stale_before=utcnow() - timedelta(seconds=10), backoff_base_seconds=0.0
            )
        )
        assert any(jid == fenced_job_id and out == "queued" for jid, out in recovered)

        # Claim attempt 2 with a distinct token2.
        claim2 = await db.run_in_session(
            lambda s: claim_job(s, job_id=fenced_job_id, worker_id="w-2")
        )
        assert claim2 is not None and claim2.attempt_token is not None
        token2 = claim2.attempt_token
        assert token2 != token1

        # Stale attempt 1 progress update is rejected.
        with pytest.raises(StaleAttemptError), db.session_scope() as session:
            update_job_progress(
                session,
                job_id=fenced_job_id,
                attempt_token=token1,
                current_stage="parsing",
                processed_files=99,
            )

        # Stale attempt 1 snapshot publication is rejected and inserts zero snapshots.
        with pytest.raises(StaleAttemptError), db.session_scope() as session:
            publish_snapshot_and_complete_job(
                session,
                job_id=fenced_job_id,
                attempt_token=token1,
                repository_id=repo_id,
                commit_sha=commit_sha,
                branch_or_ref="main",
                parser_config_version="ts-0.24-v1",
                chunk_config={},
                started_at=utcnow(),
                clone_duration_ms=1.0,
                parse_duration_ms=1.0,
                persist_started_at=time.perf_counter(),
                skipped_file_count=0,
                failed_file_count=0,
                files=[
                    FilePersistInput(
                        path="stale.py",
                        language="python",
                        size_bytes=10,
                        content_sha256="a" * 64,
                        line_count=1,
                        parse_status="parsed_ast",
                        parse_error=None,
                    )
                ],
                chunks=[],
                symbols=[],
            )

        # Attempt 2 state & baseline snapshot remain intact.
        with db.session_scope() as session:
            j2 = get_job(session, fenced_job_id)
            assert j2 is not None
            assert j2.status == "running"
            assert j2.attempt_token == token2
            assert j2.processed_files == 0
            snap_count = session.scalar(
                select(func.count(Snapshot.id)).where(Snapshot.repository_id == repo_id)
            )
            assert snap_count == 1

        # 3. Cancellation racing with snapshot publication aborts atomically without publishing.
        await db.run_in_session(lambda s: request_job_cancellation(s, job_id=fenced_job_id))
        with pytest.raises(ConflictError) as exc_info, db.session_scope() as session:
            publish_snapshot_and_complete_job(
                session,
                job_id=fenced_job_id,
                attempt_token=token2,
                repository_id=repo_id,
                commit_sha=commit_sha,
                branch_or_ref="main",
                parser_config_version="ts-0.24-v1",
                chunk_config={},
                started_at=utcnow(),
                clone_duration_ms=1.0,
                parse_duration_ms=1.0,
                persist_started_at=time.perf_counter(),
                skipped_file_count=0,
                failed_file_count=0,
                files=[],
                chunks=[],
                symbols=[],
            )
        assert exc_info.value.code == "job_cancelled"

        # Clean up cancelled job and verify baseline snapshot is still latest_snapshot_id.
        with db.session_scope() as session:
            session.execute(
                text(
                    "UPDATE indexing_jobs SET status='cancelled', current_stage='cancelled', "
                    "attempt_token=NULL, completed_at=NOW() WHERE id = :jid"
                ),
                {"jid": fenced_job_id},
            )
            repo_row = get_repository(session, repo_id)
            assert repo_row is not None
            assert repo_row.latest_snapshot_id == baseline_snap_id

        # 4. Live timed-out execution attempting a late write against PostgreSQL.
        timeout_job_id = await db.run_in_session(
            lambda s: (
                create_indexing_job(
                    s, repository_id=repo_id, requested_ref="main", max_attempts=2
                ).id
            )
        )
        t_claim = await db.run_in_session(
            lambda s: claim_job(s, job_id=timeout_job_id, worker_id="w-timeout")
        )
        assert t_claim is not None and t_claim.attempt_token is not None
        t_token = t_claim.attempt_token

        short_settings = Settings.model_construct(
            _env_file=None,
            database_url=settings.database_url,
            redis_url=settings.redis_url,
            temp_workspace_dir=str(ws_root),
            job_timeout_seconds=0.2,
            clone_timeout_seconds=5.0,
            job_retry_backoff_base_seconds=0.5,
            max_repo_size_bytes=settings.max_repo_size_bytes,
            max_file_count=settings.max_file_count,
            max_file_size_bytes=settings.max_file_size_bytes,
            max_total_indexed_bytes=settings.max_total_indexed_bytes,
            parse_timeout_seconds=settings.parse_timeout_seconds,
            chunk_max_chars=settings.chunk_max_chars,
            chunk_min_chars=settings.chunk_min_chars,
            chunk_overlap_chars=settings.chunk_overlap_chars,
            parser_config_version=settings.parser_config_version,
        )

        late_write_error: list[Exception] = []

        def _slow_then_late_clone(
            repo: CanonicalGitHubRepo,
            workspace: Path,
            branch_or_ref: str | None,
            cancel_check: Callable[[], bool],
        ) -> ClonedRepository:
            _ = repo
            time.sleep(0.45)
            # Simulate a background thread trying to write after timeout invalidated t_token.
            try:
                with db.session_scope() as session:
                    update_job_progress(
                        session,
                        job_id=timeout_job_id,
                        attempt_token=t_token,
                        current_stage="discovering",
                    )
            except Exception as exc:
                late_write_error.append(exc)
                raise
            return cloner.clone_local_fixture(
                fixture_dir, workspace, branch_or_ref=branch_or_ref, cancel_check=cancel_check
            )

        timeout_pipe = IndexingPipeline(
            settings=short_settings,
            db=db,
            clone_strategy=_slow_then_late_clone,
        )
        t_control = AttemptControl(
            job_id=timeout_job_id,
            attempt_token=t_token,
            deadline_monotonic=time.monotonic() + 0.2,
            abort_event=threading.Event(),
        )
        t_res = await timeout_pipe.execute_claimed_job(
            timeout_job_id, attempt_token=t_token, attempt_control=t_control
        )
        assert t_res.final_status == "queued"
        assert t_res.error_code == "job_timeout"
        assert t_control.abort_event.is_set()
        assert len(late_write_error) == 1
        assert isinstance(late_write_error[0], StaleAttemptError)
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
async def test_retry_stale_recovery_reconciliation_and_full_concurrency_maintenance(
    tmp_path: Path,
) -> None:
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
        claimed1 = await db.run_in_session(
            lambda s: claim_job(s, job_id=job_id, worker_id="w-retry")
        )
        assert claimed1 is not None and claimed1.attempt_token is not None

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
        res1 = await pipeline.execute_claimed_job(job_id, attempt_token=claimed1.attempt_token)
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
        assert claimed2 is not None and claimed2.attempt_token is not None
        assert claimed2.attempt_count == 2
        res2 = await pipeline.execute_claimed_job(job_id, attempt_token=claimed2.attempt_token)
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
            assert claimed_stale is not None and claimed_stale.attempt_token is not None
            dead_token = claimed_stale.attempt_token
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

        # Dead worker attempting to write after recovery is fenced out.
        with pytest.raises(StaleAttemptError), db.session_scope() as session:
            mark_job_failed_or_retry(
                session,
                job_id=job_stale_id,
                attempt_token=dead_token,
                error_code="late",
                error_message="late",
                retryable=False,
                backoff_base_seconds=0.5,
            )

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

        # 4. Live maintenance & Redis heartbeat keep running while worker slot is 100% occupied.
        slot_busy = asyncio.Event()
        release_busy = asyncio.Event()
        busy_settings = Settings.model_construct(
            _env_file=None,
            database_url=settings.database_url,
            redis_url=settings.redis_url,
            worker_concurrency=1,
            worker_id=f"live-busy-{uuid.uuid4().hex[:6]}",
            worker_poll_interval_seconds=0.1,
            worker_heartbeat_interval_seconds=0.2,
            worker_stale_job_timeout_seconds=15.0,
            worker_reconcile_interval_seconds=0.2,
            job_timeout_seconds=5.0,
            job_retry_backoff_base_seconds=0.5,
        )
        busy_runner = IndexingWorkerRunner(settings=busy_settings, db=db, queue=queue)

        async def _occupy_slot(_msg: QueuedMessage) -> None:
            try:
                slot_busy.set()
                await release_busy.wait()
            finally:
                busy_runner._semaphore.release()

        # Manually acquire the single concurrency slot via a synthetic active task.
        await busy_runner._semaphore.acquire()
        occupier = asyncio.create_task(
            _occupy_slot(QueuedMessage(message_id="0-0", job_id=uuid.uuid4(), raw_fields={}))
        )
        busy_runner._active_tasks.add(occupier)
        occupier.add_done_callback(busy_runner._on_job_task_done)
        await asyncio.wait_for(slot_busy.wait(), timeout=2.0)

        run_task = asyncio.create_task(busy_runner.run_forever())
        await asyncio.sleep(0.6)
        workers = await queue.list_active_workers()
        assert any(w.worker_id == busy_settings.worker_id and w.active_jobs == 1 for w in workers)

        busy_runner.request_stop()
        release_busy.set()
        await asyncio.wait_for(run_task, timeout=3.0)
    finally:
        if repo_id is not None:
            with db.session_scope() as session:
                session.execute(
                    text("DELETE FROM repositories WHERE id = :rid"),
                    {"rid": repo_id},
                )
        await queue.aclose()
        db.dispose()
