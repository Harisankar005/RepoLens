"""Live PostgreSQL/Redis integration tests for Phase 4 dependency graph & code intelligence."""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select

from repolens_api.core.config import Settings
from repolens_api.db.models import GraphEdge, GraphNode
from repolens_api.db.repository_store import (
    create_indexing_job,
    get_repository,
    request_job_cancellation,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.graph.analysis import (
    analyze_impact,
    detect_cycles,
    explore_neighborhood,
    find_shortest_dependency_path,
    get_graph_summary,
    get_node_dependencies_or_dependents,
)
from repolens_api.graph.rag_context import fetch_bounded_graph_context
from repolens_api.ingestion import GitCloner
from repolens_api.rag.generator import DeterministicTestGenerationProvider
from repolens_api.rag.service import RagService
from repolens_api.retrieval.fusion import build_grounded_context
from repolens_api.retrieval.lexical import lexical_search_chunks
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker.pipeline import IndexingPipeline

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION_TESTS") != "1",
    reason="Set RUN_INTEGRATION_TESTS=1 to run live Postgres/Redis Phase 4 integration tests.",
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _alembic_upgrade_head(db_url: str) -> None:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def _create_polyglot_graph_repo(repo_dir: Path, *, message: str = "init") -> str:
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
    (repo_dir / "app").mkdir(exist_ok=True)
    (repo_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "app" / "core.py").write_text(
        "def core_hash(value: str) -> str:\n    return value.strip()\n",
        encoding="utf-8",
    )
    # Mutual cycle between cycle_a.py and cycle_b.py
    (repo_dir / "app" / "cycle_a.py").write_text(
        "from . import cycle_b\n\n"
        "def ping_a(n: int) -> int:\n"
        "    if n <= 0:\n        return 0\n"
        "    return cycle_b.pong_b(n - 1)\n",
        encoding="utf-8",
    )
    (repo_dir / "app" / "cycle_b.py").write_text(
        "from . import cycle_a\n\ndef pong_b(n: int) -> int:\n    return cycle_a.ping_a(n)\n",
        encoding="utf-8",
    )
    (repo_dir / "app" / "service.py").write_text(
        "from .core import core_hash\n"
        "from .cycle_a import ping_a\n\n"
        "def run_pipeline(raw: str) -> str:\n"
        "    ping_a(1)\n"
        "    return core_hash(raw)\n",
        encoding="utf-8",
    )
    (repo_dir / "app" / "api.py").write_text(
        "from .service import run_pipeline\n\n"
        "def handle_request(payload: str) -> str:\n"
        "    return run_pipeline(payload)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


@pytest.mark.asyncio
async def test_phase4_graph_publication_analysis_cycles_impact_and_isolation(
    tmp_path: Path,
) -> None:
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())

    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        slug = f"p4-graph-{uuid.uuid4().hex[:8]}"
        repo_url = f"https://github.com/repolens-it/{slug}"
        fixture_v1 = tmp_path / "repo_v1"
        _create_polyglot_graph_repo(fixture_v1, message="v1")

        cloner = GitCloner()
        pipeline = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
                fixture_v1, ws, branch_or_ref=ref, cancel_check=cc
            ),
        )

        # 1. Index snapshot v1 atomically
        with db.session_scope() as session:
            repo = upsert_repository(
                session, canonical_url=repo_url, owner="repolens-it", name=slug
            )
            job = create_indexing_job(
                session, repository_id=repo.id, requested_ref="main", max_attempts=2
            )
            repo_id = repo.id
            job_id = job.id
            from repolens_api.db.repository_store import claim_job

            claimed = claim_job(session, job_id=job_id, worker_id="it-p4-1")
            assert claimed is not None and claimed.attempt_token is not None
            token1 = claimed.attempt_token

        res1 = await pipeline.execute_claimed_job(job_id, attempt_token=token1)
        assert res1.final_status == "completed"
        assert res1.snapshot_id is not None
        snap1_id = res1.snapshot_id

        # Verify summary, cycles, shortest path, impact analysis, and bounded neighborhood
        with db.session_scope() as session:
            summary = get_graph_summary(
                session,
                repository_id=repo_id,
                snapshot_id=snap1_id,
                commit_sha="v1",
            )
            assert summary.total_nodes > 0
            assert summary.total_edges > 0
            assert summary.cycle_count is not None and summary.cycle_count >= 1
            assert summary.cyclic_node_count is not None and summary.cyclic_node_count >= 2

            cycles, cyc_total, _ = detect_cycles(session, snapshot_id=snap1_id, node_type="file")
            assert cyc_total >= 1
            cycle_labels = {n.label for c in cycles for n in c.nodes}
            assert "app/cycle_a.py" in cycle_labels
            assert "app/cycle_b.py" in cycle_labels

            # Impact on app/core.py should reach service.py (direct) and api.py (transitive)
            impact = analyze_impact(
                session,
                snapshot_id=snap1_id,
                file_path="app/core.py",
                max_depth=3,
            )
            direct_labels = {n.label for n in impact.direct_dependents}
            trans_labels = {n.label for n in impact.transitive_dependents}
            assert "app/service.py" in direct_labels
            assert "app/api.py" in trans_labels
            assert impact.affected_file_count >= 2
            assert "static AST" in impact.disclaimer

            # Shortest path from app/api.py -> app/core.py
            api_node = session.scalar(
                select(GraphNode).where(
                    GraphNode.snapshot_id == snap1_id,
                    GraphNode.file_path == "app/api.py",
                    GraphNode.node_type == "file",
                )
            )
            core_node = session.scalar(
                select(GraphNode).where(
                    GraphNode.snapshot_id == snap1_id,
                    GraphNode.file_path == "app/core.py",
                    GraphNode.node_type == "file",
                )
            )
            assert api_node is not None and core_node is not None
            path_res = find_shortest_dependency_path(
                session,
                snapshot_id=snap1_id,
                source_node_id=api_node.id,
                target_node_id=core_node.id,
                max_depth=4,
            )
            assert path_res.found is True
            assert path_res.distance == 2
            assert [n.label for n in path_res.nodes] == [
                "app/api.py",
                "app/service.py",
                "app/core.py",
            ]

            # Bounded neighborhood respects max_nodes cap
            nb = explore_neighborhood(
                session,
                snapshot_id=snap1_id,
                root_node_id=core_node.id,
                max_nodes=2,
                depth=3,
            )
            assert len(nb.nodes) <= 2
            assert nb.truncated is True

            # Reverse dependents lookup
            rev = get_node_dependencies_or_dependents(
                session,
                snapshot_id=snap1_id,
                node_id=core_node.id,
                direction="incoming",
                depth=2,
            )
            assert rev.total >= 2

            # RAG bounded graph context is snapshot-scoped and populates prompt context
            lex_chunks = lexical_search_chunks(
                session,
                repository_id=repo_id,
                snapshot_id=snap1_id,
                query="run_pipeline",
                top_k=5,
            )
            assert len(lex_chunks) >= 1
            grounded = build_grounded_context(
                lex_chunks, owner="repolens-it", name=slug, commit_sha="v1"
            )
            rag_graph = fetch_bounded_graph_context(
                session, snapshot_id=snap1_id, context=grounded, max_edges=8
            )
            assert len(rag_graph.edges) >= 1
            assert rag_graph.prompt_block is not None

        # Verify graph-assisted RAG preserves citation verification and abstention
        retriever = HybridRetriever(settings=settings, db=db, embedding_provider=None)
        rag = RagService(
            settings=settings,
            retriever=retriever,
            generator=DeterministicTestGenerationProvider(),
            db=db,
        )
        ans = await rag.ask(
            repository_id=repo_id,
            owner="repolens-it",
            name=slug,
            canonical_url=repo_url,
            snapshot_id=snap1_id,
            commit_sha="v1",
            question="How does run_pipeline work in app/service.py?",
            mode="lexical",
        )
        assert ans.insufficient_evidence is False
        assert ans.graph_context_edges_count >= 1
        assert len(ans.citations) >= 1

        # 2. Cancelled second attempt must preserve snap1 graph untouched
        with db.session_scope() as session:
            job2 = create_indexing_job(
                session, repository_id=repo_id, requested_ref="main", max_attempts=1
            )
            claimed2 = claim_job(session, job_id=job2.id, worker_id="it-p4-2")
            assert claimed2 is not None and claimed2.attempt_token is not None
            token2 = claimed2.attempt_token
            request_job_cancellation(session, job_id=job2.id)

        res2 = await pipeline.execute_claimed_job(job2.id, attempt_token=token2)
        assert res2.final_status == "cancelled"

        with db.session_scope() as session:
            repo_after = get_repository(session, repo_id)
            assert repo_after is not None
            assert repo_after.latest_snapshot_id == snap1_id
            edge_count = int(
                session.scalar(
                    select(func.count(GraphEdge.id)).where(GraphEdge.snapshot_id == snap1_id)
                )
                or 0
            )
            assert edge_count == summary.total_edges
    finally:
        db.dispose()
