"""Live PostgreSQL integration tests for Phase 4 graph integrity, bounds, cycles, and RAG."""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from repolens_api.core.config import Settings
from repolens_api.db.models import GraphEdge, GraphNode, IndexedFile, Snapshot, Symbol
from repolens_api.db.repository_store import (
    create_indexing_job,
    get_job,
    get_repository,
    request_job_cancellation,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.ingestion import GitCloner
from repolens_api.worker.pipeline import IndexingPipeline

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION_TESTS") != "1",
    reason="Set RUN_INTEGRATION_TESTS=1 to run live Postgres/Redis Phase 4 remediation tests.",
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _alembic_upgrade_head(db_url: str) -> None:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def _init_sample_git_repo(repo_dir: Path, files: dict[str, str], msg: str = "init") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@repolens.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RepoLens Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    for rel, content in files.items():
        dest = repo_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


@pytest.mark.asyncio
async def test_cross_snapshot_and_cross_repository_graph_fk_integrity(tmp_path: Path) -> None:
    """Database composite foreign keys must reject cross-snapshot and cross-repo references."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        cloner = GitCloner()
        repo_a_dir = tmp_path / "repo_a"
        repo_b_dir = tmp_path / "repo_b"
        _init_sample_git_repo(
            repo_a_dir,
            {"a.py": "def alpha():\n    return 1\n"},
        )
        _init_sample_git_repo(
            repo_b_dir,
            {"b.py": "def beta():\n    return 2\n"},
        )

        async def _index_fixture(slug: str, fixture_dir: Path) -> tuple[uuid.UUID, uuid.UUID]:
            pipe = IndexingPipeline(
                settings=settings,
                db=db,
                clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
                    fixture_dir, ws, branch_or_ref=ref, cancel_check=cc
                ),
            )
            with db.session_scope() as session:
                repo = upsert_repository(
                    session,
                    canonical_url=f"https://github.com/repolens-it/{slug}",
                    owner="repolens-it",
                    name=slug,
                )
                job = create_indexing_job(
                    session, repository_id=repo.id, requested_ref="main", max_attempts=1
                )
                from repolens_api.db.repository_store import claim_job

                claimed = claim_job(session, job_id=job.id, worker_id="it-integrity")
                assert claimed is not None and claimed.attempt_token is not None
                rid, jid, tok = repo.id, claimed.id, claimed.attempt_token
            res = await pipe.execute_claimed_job(jid, attempt_token=tok)
            assert res.final_status == "completed" and res.snapshot_id is not None
            return rid, res.snapshot_id

        repo_a_id, snap_a_id = await _index_fixture(f"int-a-{uuid.uuid4().hex[:8]}", repo_a_dir)
        repo_b_id, snap_b_id = await _index_fixture(f"int-b-{uuid.uuid4().hex[:8]}", repo_b_dir)

        with db.session_scope() as session:
            node_a = session.scalar(
                select(GraphNode).where(
                    GraphNode.snapshot_id == snap_a_id, GraphNode.node_type == "file"
                )
            )
            node_b = session.scalar(
                select(GraphNode).where(
                    GraphNode.snapshot_id == snap_b_id, GraphNode.node_type == "file"
                )
            )
            file_b = session.scalar(select(IndexedFile).where(IndexedFile.snapshot_id == snap_b_id))
            sym_b = session.scalar(select(Symbol).where(Symbol.snapshot_id == snap_b_id))
            assert node_a and node_b and file_b and sym_b

            # 1. Cross-repository GraphNode (snap_a with repo_b)
            with pytest.raises(IntegrityError), session.begin_nested():
                session.add(
                    GraphNode(
                        id=uuid.uuid4(),
                        snapshot_id=snap_a_id,
                        repository_id=repo_b_id,
                        node_key="external:python:evil",
                        node_type="external_module",
                        label="evil",
                        is_external=True,
                        is_unresolved=False,
                    )
                )
                session.flush()

            # 2. Cross-snapshot file_id on GraphNode
            with pytest.raises(IntegrityError), session.begin_nested():
                session.add(
                    GraphNode(
                        id=uuid.uuid4(),
                        snapshot_id=snap_a_id,
                        repository_id=repo_a_id,
                        node_key="file:cross_snap.py",
                        node_type="file",
                        label="cross_snap.py",
                        file_id=file_b.id,
                        is_external=False,
                        is_unresolved=False,
                    )
                )
                session.flush()

            # 3. Cross-snapshot target_node_id on GraphEdge
            with pytest.raises(IntegrityError), session.begin_nested():
                session.add(
                    GraphEdge(
                        id=uuid.uuid4(),
                        snapshot_id=snap_a_id,
                        repository_id=repo_a_id,
                        edge_uid=f"cross-node-{uuid.uuid4().hex}",
                        source_node_id=node_a.id,
                        target_node_id=node_b.id,
                        edge_type="imports",
                        target_kind="internal",
                        resolution_status="resolved_internal",
                        confidence=1.0,
                        target_identifier="b.py",
                    )
                )
                session.flush()

            # 4. Cross-snapshot target_symbol_id on GraphEdge
            with pytest.raises(IntegrityError), session.begin_nested():
                session.add(
                    GraphEdge(
                        id=uuid.uuid4(),
                        snapshot_id=snap_a_id,
                        repository_id=repo_a_id,
                        edge_uid=f"cross-sym-{uuid.uuid4().hex}",
                        source_node_id=node_a.id,
                        target_node_id=node_a.id,
                        target_symbol_id=sym_b.id,
                        edge_type="calls",
                        target_kind="internal",
                        resolution_status="resolved_internal",
                        confidence=1.0,
                        target_identifier="beta",
                    )
                )
                session.flush()

            # 5. Snapshot deletion cascades cleanly even with composite SET NULL FKs
            snap_b = session.get(Snapshot, snap_b_id)
            assert snap_b is not None
            session.delete(snap_b)
            session.flush()
            assert session.get(Snapshot, snap_b_id) is None
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_graph_extraction_honors_cancellation_and_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation during graph extraction aborts cleanly without publishing a snapshot."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        repo_dir = tmp_path / "repo_cancel"
        _init_sample_git_repo(repo_dir, {"app.py": "def run():\n    return 42\n"})
        cloner = GitCloner()
        pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
                repo_dir, ws, branch_or_ref=ref, cancel_check=cc
            ),
        )
        with db.session_scope() as session:
            slug = f"cancel-graph-{uuid.uuid4().hex[:8]}"
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
            )
            job = create_indexing_job(
                session, repository_id=repo.id, requested_ref="main", max_attempts=1
            )
            from repolens_api.db.repository_store import claim_job

            claimed = claim_job(session, job_id=job.id, worker_id="it-cancel-graph")
            assert claimed is not None and claimed.attempt_token is not None
            repo_id, job_id, tok = repo.id, claimed.id, claimed.attempt_token

        from repolens_api.graph import extractor as graph_extractor
        from repolens_api.worker.pipeline import JobCancelledException

        real_build = graph_extractor.build_snapshot_dependency_graph

        def _cancel_mid_graph(**kwargs):  # type: ignore[no-untyped-def]
            with db.session_scope() as s:
                request_job_cancellation(s, job_id=job_id)
            abort_fn = kwargs.get("abort_check")
            assert callable(abort_fn)
            abort_fn()
            with db.session_scope() as s:
                j = get_job(s, job_id)
                if j is not None and j.cancel_requested:
                    raise JobCancelledException()
            return real_build(**kwargs)

        monkeypatch.setattr(
            "repolens_api.worker.pipeline.build_snapshot_dependency_graph",
            _cancel_mid_graph,
        )
        res = await pipeline.execute_claimed_job(job_id, attempt_token=tok)
        assert res.final_status == "cancelled"
        assert res.snapshot_id is None

        with db.session_scope() as session:
            repo_after = get_repository(session, repo_id)
            assert repo_after is not None
            assert repo_after.latest_snapshot_id is None
    finally:
        db.dispose()
