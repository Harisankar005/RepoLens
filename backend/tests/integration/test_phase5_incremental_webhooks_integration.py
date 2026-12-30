"""Live PostgreSQL/Redis integration tests for Phase 5 incremental indexing & webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select, text

from repolens_api.ai.embeddings import DeterministicTestEmbeddingProvider
from repolens_api.api.dependencies import get_database, get_job_queue
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ConflictError, StaleAttemptError
from repolens_api.db.base import utcnow
from repolens_api.db.embedding_store import (
    claim_embedding_job,
    create_embedding_job,
    get_snapshot_embedding_state,
    parse_pgvector_literal,
    request_embedding_job_cancellation,
)
from repolens_api.db.models import (
    ChunkEmbedding,
    CodeChunk,
    GraphEdge,
    GraphNode,
    IndexedFile,
    IndexingJob,
    Snapshot,
    Symbol,
    WebhookDelivery,
)
from repolens_api.db.repository_store import (
    claim_job,
    cleanup_repository_snapshots,
    create_indexing_job,
    delete_snapshot_safely,
    get_job,
    get_repository,
    mark_job_failed_or_retry,
    recover_stale_jobs,
    request_job_cancellation,
    set_snapshot_retention_protection,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.db.webhook_store import ingest_github_webhook_event
from repolens_api.graph.analysis import analyze_impact, get_graph_summary
from repolens_api.ingestion import GitCloner
from repolens_api.main import create_app
from repolens_api.rag.generator import DeterministicTestGenerationProvider
from repolens_api.rag.service import RagService
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker.embedding_pipeline import EmbeddingPipeline
from repolens_api.worker.pipeline import IndexingPipeline
from repolens_api.worker.queue import RedisJobQueue
from repolens_api.worker.runner import IndexingWorkerRunner

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION_TESTS") != "1",
    reason="Set RUN_INTEGRATION_TESTS=1 to run live Postgres/Redis Phase 5 integration tests.",
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _alembic_upgrade_head(db_url: str) -> None:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def _git_commit_files(
    repo_dir: Path,
    files: dict[str, str | None],
    *,
    message: str,
    init: bool = False,
) -> str:
    if init:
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
        target = repo_dir / rel
        if content is None:
            if target.exists():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()


def _canonicalize_snapshot(session: Any, snapshot_id: uuid.UUID) -> dict[str, Any]:
    snap = session.get(Snapshot, snapshot_id)
    assert snap is not None
    files = list(
        session.scalars(
            select(IndexedFile)
            .where(IndexedFile.snapshot_id == snapshot_id)
            .order_by(IndexedFile.path)
        )
    )
    chunks = list(
        session.execute(
            select(CodeChunk, IndexedFile.path)
            .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
            .where(CodeChunk.snapshot_id == snapshot_id)
            .order_by(IndexedFile.path, CodeChunk.chunk_index)
        ).all()
    )
    symbols = list(
        session.execute(
            select(Symbol, IndexedFile.path)
            .join(IndexedFile, Symbol.file_id == IndexedFile.id)
            .where(Symbol.snapshot_id == snapshot_id)
            .order_by(IndexedFile.path, Symbol.qualified_name, Symbol.start_byte)
        ).all()
    )
    nodes = list(
        session.scalars(
            select(GraphNode)
            .where(GraphNode.snapshot_id == snapshot_id)
            .order_by(GraphNode.node_key)
        )
    )
    edges = list(
        session.scalars(
            select(GraphEdge)
            .where(GraphEdge.snapshot_id == snapshot_id)
            .order_by(GraphEdge.edge_uid)
        )
    )
    return {
        "commit_sha": snap.commit_sha,
        "files": [
            (f.path, f.language, f.size_bytes, f.content_sha256, f.line_count, f.parse_status)
            for f in files
        ],
        "chunks": [
            (
                path,
                c.chunk_uid,
                c.chunk_index,
                c.source_text,
                c.lexical_text,
                c.chunk_type,
                c.qualified_name,
                c.start_line,
                c.end_line,
                c.start_byte,
                c.end_byte,
                c.content_sha256,
            )
            for c, path in chunks
        ],
        "symbols": [
            (
                path,
                s.name,
                s.qualified_name,
                s.symbol_type,
                s.scope,
                s.signature,
                s.start_line,
                s.end_line,
                s.start_byte,
                s.end_byte,
            )
            for s, path in symbols
        ],
        "nodes": [
            (
                n.node_key,
                n.node_type,
                n.label,
                n.qualified_name,
                n.language,
                n.file_path,
                n.is_external,
                n.is_unresolved,
                n.in_degree,
                n.out_degree,
                n.scc_id is not None,
            )
            for n in nodes
        ],
        "edges": [
            (
                e.edge_uid,
                e.edge_type,
                e.target_kind,
                e.resolution_status,
                e.confidence,
                e.target_identifier,
                e.source_start_line,
                e.source_end_line,
            )
            for e in edges
        ],
        "scc_counts": (
            snap.graph_cycle_count,
            snap.graph_cyclic_node_count,
            snap.graph_file_cycle_count,
            snap.graph_symbol_cycle_count,
        ),
    }


async def _run_job(
    db: Database,
    settings: Settings,
    fixture_dir: Path,
    *,
    repo_id: uuid.UUID,
    mode: str = "auto",
) -> tuple[uuid.UUID, uuid.UUID | None, str]:
    cloner = GitCloner()
    pipe = IndexingPipeline(
        settings=settings,
        db=db,
        clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
            fixture_dir, ws, branch_or_ref=ref, cancel_check=cc
        ),
    )
    with db.session_scope() as session:
        job = create_indexing_job(
            session,
            repository_id=repo_id,
            requested_ref="main",
            max_attempts=2,
            indexing_mode=mode,
        )
        claimed = claim_job(session, job_id=job.id, worker_id="it-p5")
        assert claimed is not None and claimed.attempt_token is not None
        jid, tok = claimed.id, claimed.attempt_token
    res = await pipe.execute_claimed_job(jid, attempt_token=tok)
    return jid, res.snapshot_id, res.final_status


@pytest.mark.asyncio
async def test_incremental_equivalence_embedding_reuse_and_rag_graph_after_changes(
    tmp_path: Path,
) -> None:
    """Verify logical equivalence between incremental and full rebuild across add, modify,
    rename, delete, cross-file graph resolution updates, embedding reuse, search, and RAG."""
    settings = Settings(
        embedding_provider="deterministic_test",
        embedding_model="gemini-embedding-001",
        embedding_dimensions=1536,
        embedding_config_version=f"emb-it-{uuid.uuid4().hex[:8]}",
        snapshot_retention_count=5,
    )
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        repo_dir = tmp_path / "inc_repo"
        sha1 = _git_commit_files(
            repo_dir,
            {
                "pkg/__init__.py": "",
                "pkg/core.py": (
                    "def compute_token(seed: str) -> str:\n    return seed.strip().upper()\n"
                ),
                "pkg/unchanged_caller.py": (
                    "from .core import compute_token\n"
                    "from .legacy import obsolete_fn\n\n"
                    "def call_both(v: str) -> str:\n"
                    "    return compute_token(v) + obsolete_fn()\n"
                ),
                "pkg/legacy.py": "def obsolete_fn() -> str:\n    return 'old'\n",
                "pkg/helper_old.py": "def helper_value() -> int:\n    return 7\n",
                "web/client.ts": (
                    "export function greetUser(name: string): string {\n"
                    "  return `Hello ${name}`;\n"
                    "}\n"
                ),
            },
            message="commit 1",
            init=True,
        )

        slug_inc = f"p5-inc-{uuid.uuid4().hex[:8]}"
        slug_full = f"p5-full-{uuid.uuid4().hex[:8]}"
        with db.session_scope() as session:
            repo_inc = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug_inc}",
                owner="repolens-it",
                name=slug_inc,
            )
            repo_full = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug_full}",
                owner="repolens-it",
                name=slug_full,
            )
            repo_inc_id, repo_full_id = repo_inc.id, repo_full.id

        # 1. Index commit 1 on incremental repo
        _j1, snap1_id, s1 = await _run_job(db, settings, repo_dir, repo_id=repo_inc_id, mode="auto")
        assert s1 == "completed" and snap1_id is not None

        # Embed commit 1 with deterministic provider
        with db.session_scope() as session:
            ejob1 = create_embedding_job(
                session,
                repository_id=repo_inc_id,
                snapshot_id=snap1_id,
                model_name=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                config_version=settings.embedding_config_version,
                max_attempts=2,
            )
            claimed_e1 = claim_embedding_job(session, job_id=ejob1.id, worker_id="it-emb-1")
            assert claimed_e1 is not None and claimed_e1.attempt_token is not None
            e1_id, e1_tok = claimed_e1.id, claimed_e1.attempt_token

        emb_pipe = EmbeddingPipeline(
            settings=settings,
            db=db,
            provider_factory=lambda s: DeterministicTestEmbeddingProvider(
                model_name=s.embedding_model,
                dimensions=s.embedding_dimensions,
                config_version=s.embedding_config_version,
            ),
        )
        eres1 = await emb_pipe.execute_claimed_job(e1_id, attempt_token=e1_tok)
        assert eres1.final_status == "completed" and eres1.provider_requests >= 1

        # 2. Commit 2: modify core.py, add new_service.py, delete legacy.py, rename helper_old
        sha2 = _git_commit_files(
            repo_dir,
            {
                "pkg/core.py": (
                    "def compute_token(seed: str) -> str:\n"
                    "    return seed.strip().lower()\n\n"
                    "def verify_signature_v2(raw: str) -> bool:\n"
                    "    return len(raw) > 3\n"
                ),
                "pkg/legacy.py": None,
                "pkg/helper_old.py": None,
                "pkg/helper_new.py": "def helper_value() -> int:\n    return 7\n",
                "pkg/new_service.py": (
                    "from .core import verify_signature_v2\n"
                    "from .helper_new import helper_value\n\n"
                    "def run_v2(raw: str) -> int:\n"
                    "    return helper_value() if verify_signature_v2(raw) else 0\n"
                ),
            },
            message="commit 2: add/modify/delete/rename",
        )
        assert sha2 != sha1

        # Run incremental indexing on repo_inc, and full rebuild on repo_full at commit 2
        j2, snap2_inc_id, s2 = await _run_job(
            db, settings, repo_dir, repo_id=repo_inc_id, mode="auto"
        )
        assert s2 == "completed" and snap2_inc_id is not None

        _, snap2_full_id, s2_full = await _run_job(
            db, settings, repo_dir, repo_id=repo_full_id, mode="full"
        )
        assert s2_full == "completed" and snap2_full_id is not None

        with db.session_scope() as session:
            job2_row = get_job(session, j2)
            assert job2_row is not None
            assert job2_row.indexing_mode == "incremental"
            assert job2_row.reused_files >= 2  # __init__.py, unchanged_caller.py, client.ts
            assert job2_row.reparsed_files >= 3  # core.py, helper_new.py, new_service.py
            assert job2_row.reused_chunks >= 1

            snap2_inc = session.get(Snapshot, snap2_inc_id)
            assert snap2_inc is not None
            assert snap2_inc.parent_snapshot_id == snap1_id
            assert snap2_inc.diff_summary_json["deleted_files"] == 1
            assert snap2_inc.diff_summary_json["renamed_files"] == 1
            assert "pkg/legacy.py" in snap2_inc.diff_summary_json["deleted_paths"]

            # Logical equivalence check: incremental snapshot vs full rebuild at commit 2
            canon_inc = _canonicalize_snapshot(session, snap2_inc_id)
            canon_full = _canonicalize_snapshot(session, snap2_full_id)
            assert canon_inc == canon_full

            # Unchanged caller's edge to deleted legacy.obsolete_fn must become unresolved
            stale_internal = session.scalars(
                select(GraphEdge).where(
                    GraphEdge.snapshot_id == snap2_inc_id,
                    GraphEdge.target_identifier.ilike("%obsolete_fn%"),
                )
            ).all()
            assert stale_internal
            assert all(e.target_kind == "unresolved" for e in stale_internal)

            # Graph impact on modified pkg/core.py reflects new_service.py
            imp = analyze_impact(
                session, snapshot_id=snap2_inc_id, file_path="pkg/core.py", max_depth=3
            )
            dep_paths = {d.file_path for d in imp.direct_dependents}
            assert "pkg/new_service.py" in dep_paths

        # 3. Embed commit 2 and verify cache reuse for unchanged chunks
        with db.session_scope() as session:
            ejob2 = create_embedding_job(
                session,
                repository_id=repo_inc_id,
                snapshot_id=snap2_inc_id,
                model_name=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                config_version=settings.embedding_config_version,
                max_attempts=2,
            )
            claimed_e2 = claim_embedding_job(session, job_id=ejob2.id, worker_id="it-emb-2")
            assert claimed_e2 is not None and claimed_e2.attempt_token is not None
            e2_id, e2_tok = claimed_e2.id, claimed_e2.attempt_token

        eres2 = await emb_pipe.execute_claimed_job(e2_id, attempt_token=e2_tok)
        assert eres2.final_status == "completed"
        assert eres2.cache_hits >= 1  # unchanged client.ts & unchanged_caller.py reused from cache!

        # Deterministic embedding equivalence check (distinct from source/index equivalence):
        # Embed full-rebuild snapshot under a fresh config_version so it computes every vector
        # without cache hits, then compare every vector against the incremental cached vectors.
        full_emb_settings = Settings(
            embedding_provider="deterministic_test",
            embedding_model=settings.embedding_model,
            embedding_dimensions=settings.embedding_dimensions,
            embedding_config_version=f"emb-full-{uuid.uuid4().hex[:8]}",
            snapshot_retention_count=5,
        )
        with db.session_scope() as session:
            ejob_full = create_embedding_job(
                session,
                repository_id=repo_full_id,
                snapshot_id=snap2_full_id,
                model_name=full_emb_settings.embedding_model,
                dimensions=full_emb_settings.embedding_dimensions,
                config_version=full_emb_settings.embedding_config_version,
                max_attempts=2,
            )
            claimed_ef = claim_embedding_job(session, job_id=ejob_full.id, worker_id="it-emb-full")
            assert claimed_ef is not None and claimed_ef.attempt_token is not None
            ef_id, ef_tok = claimed_ef.id, claimed_ef.attempt_token
        emb_pipe_full = EmbeddingPipeline(
            settings=full_emb_settings,
            db=db,
            provider_factory=lambda s: DeterministicTestEmbeddingProvider(
                model_name=s.embedding_model,
                dimensions=s.embedding_dimensions,
                config_version=s.embedding_config_version,
            ),
        )
        eres_full = await emb_pipe_full.execute_claimed_job(ef_id, attempt_token=ef_tok)
        assert eres_full.final_status == "completed" and eres_full.cache_hits == 0

        with db.session_scope() as session:
            inc_embs = list(
                session.execute(
                    select(IndexedFile.path, CodeChunk.chunk_index, ChunkEmbedding)
                    .join(CodeChunk, ChunkEmbedding.chunk_id == CodeChunk.id)
                    .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
                    .where(
                        ChunkEmbedding.snapshot_id == snap2_inc_id,
                        ChunkEmbedding.config_version == settings.embedding_config_version,
                    )
                    .order_by(IndexedFile.path, CodeChunk.chunk_index)
                ).all()
            )
            full_embs = list(
                session.execute(
                    select(IndexedFile.path, CodeChunk.chunk_index, ChunkEmbedding)
                    .join(CodeChunk, ChunkEmbedding.chunk_id == CodeChunk.id)
                    .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
                    .where(
                        ChunkEmbedding.snapshot_id == snap2_full_id,
                        ChunkEmbedding.config_version == full_emb_settings.embedding_config_version,
                    )
                    .order_by(IndexedFile.path, CodeChunk.chunk_index)
                ).all()
            )
            assert len(inc_embs) == len(full_embs) and len(inc_embs) > 0
            for (p_i, idx_i, ce_i), (p_f, idx_f, ce_f) in zip(inc_embs, full_embs, strict=True):
                assert (p_i, idx_i) == (p_f, idx_f)
                assert ce_i.model_name == ce_f.model_name
                assert ce_i.dimensions == ce_f.dimensions
                assert ce_i.token_count == ce_f.token_count
                v_i = parse_pgvector_literal(ce_i.embedding)
                v_f = parse_pgvector_literal(ce_f.embedding)
                assert len(v_i) == len(v_f) == settings.embedding_dimensions
                assert max(abs(a - b) for a, b in zip(v_i, v_f, strict=True)) < 1e-5

        # Cache invalidation check: different dimension or config_version produces 0 cache hits
        with db.session_scope() as session:
            emb_state = get_snapshot_embedding_state(
                session,
                snapshot_id=snap2_inc_id,
                model_name=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                config_version=settings.embedding_config_version,
            )
            assert emb_state is not None and emb_state.status == "ready"
            mismatched_count = int(
                session.scalar(
                    select(func.count(ChunkEmbedding.id)).where(
                        ChunkEmbedding.snapshot_id == snap2_inc_id,
                        ChunkEmbedding.dimensions == 768,
                    )
                )
                or 0
            )
            assert mismatched_count == 0

        # 4. Search & RAG on incremental snapshot find verify_signature_v2 and drop legacy.py
        retriever = HybridRetriever(
            settings=settings,
            db=db,
            embedding_provider=DeterministicTestEmbeddingProvider(
                model_name=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                config_version=settings.embedding_config_version,
            ),
        )
        search_res = await retriever.retrieve(
            repository_id=repo_inc_id,
            snapshot_id=snap2_inc_id,
            commit_sha=sha2,
            query="verify_signature_v2",
            mode="hybrid",
            top_k=5,
        )
        assert any(c.file_path == "pkg/core.py" for c in search_res.chunks)
        assert not any(c.file_path == "pkg/legacy.py" for c in search_res.chunks)

        rag = RagService(
            settings=settings,
            retriever=retriever,
            generator=DeterministicTestGenerationProvider(),
            db=db,
        )
        ans = await rag.ask(
            repository_id=repo_inc_id,
            owner="repolens-it",
            name=slug_inc,
            canonical_url=f"https://github.com/repolens-it/{slug_inc}",
            snapshot_id=snap2_inc_id,
            commit_sha=sha2,
            question="How does verify_signature_v2 work in pkg/core.py?",
            mode="hybrid",
        )
        assert ans.insufficient_evidence is False
        assert any(c.file_path == "pkg/core.py" for c in ans.citations)

        # 5. No-change update on same commit SHA
        j_nc, snap_nc_id, s_nc = await _run_job(
            db, settings, repo_dir, repo_id=repo_inc_id, mode="auto"
        )
        assert s_nc == "completed"
        assert snap_nc_id == snap2_inc_id
        with db.session_scope() as session:
            j_nc_row = get_job(session, j_nc)
            assert j_nc_row is not None
            assert j_nc_row.indexing_mode == "no_change"
            assert j_nc_row.current_stage == "completed_no_change"
            assert j_nc_row.reparsed_files == 0

        # 6. Non-ancestor diverged commit triggers explicit full rebuild fallback
        subprocess.run(
            ["git", "checkout", "--orphan", "rewritten"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
        sha_div = _git_commit_files(
            repo_dir,
            {"pkg/core.py": "def diverged_fn() -> int:\n    return 99\n"},
            message="rewritten history",
        )
        subprocess.run(
            ["git", "branch", "-M", "rewritten", "main"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
        j_div, snap_div_id, s_div = await _run_job(
            db, settings, repo_dir, repo_id=repo_inc_id, mode="auto"
        )
        assert s_div == "completed" and snap_div_id is not None and snap_div_id != snap2_inc_id
        with db.session_scope() as session:
            j_div_row = get_job(session, j_div)
            assert j_div_row is not None
            assert j_div_row.indexing_mode == "full"
            assert j_div_row.fallback_reason in {"non_ancestor_commit", "history_unavailable"}
            summary_div = get_graph_summary(
                session, repository_id=repo_inc_id, snapshot_id=snap_div_id, commit_sha=sha_div
            )
            assert summary_div.total_nodes >= 2
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_webhooks_coalescing_out_of_order_and_snapshot_retention(tmp_path: Path) -> None:
    """Verify webhook deduplication, out-of-order rejection, coalescing, cancellation,
    and retention cleanup with explicit active & pinned snapshot protection."""
    settings = Settings(snapshot_retention_count=5, snapshot_retention_max_age_days=0)
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        slug = f"p5-wh-{uuid.uuid4().hex[:8]}"
        repo_dir = tmp_path / "wh_repo"
        sha1 = _git_commit_files(
            repo_dir, {"app.py": "def v1():\n    return 1\n"}, message="v1", init=True
        )
        with db.session_scope() as session:
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
            )
            repo.default_branch = "main"
            repo_id = repo.id

        _, snap1_id, s1 = await _run_job(db, settings, repo_dir, repo_id=repo_id, mode="full")
        assert s1 == "completed" and snap1_id is not None

        _git_commit_files(repo_dir, {"app.py": "def v2():\n    return 2\n"}, message="v2")
        _, snap2_id, s2 = await _run_job(db, settings, repo_dir, repo_id=repo_id, mode="auto")
        assert s2 == "completed" and snap2_id is not None

        sha3 = _git_commit_files(repo_dir, {"app.py": "def v3():\n    return 3\n"}, message="v3")
        _, snap3_id, s3 = await _run_job(db, settings, repo_dir, repo_id=repo_id, mode="auto")
        assert s3 == "completed" and snap3_id is not None

        # Pin snap1 against retention cleanup, keep snap3 as latest, and prune snap2
        with db.session_scope() as session:
            set_snapshot_retention_protection(
                session, repository_id=repo_id, snapshot_id=snap1_id, protected=True
            )
            with pytest.raises(ConflictError):
                delete_snapshot_safely(session, repository_id=repo_id, snapshot_id=snap3_id)
            with pytest.raises(ConflictError):
                delete_snapshot_safely(session, repository_id=repo_id, snapshot_id=snap1_id)

            cleanup_res = cleanup_repository_snapshots(
                session, repository_id=repo_id, retention_count=1, max_age_days=0
            )
            assert snap2_id in cleanup_res.deleted_snapshot_ids
            assert snap1_id in cleanup_res.preserved_snapshot_ids
            assert snap3_id in cleanup_res.preserved_snapshot_ids
            assert session.get(Snapshot, snap2_id) is None
            assert session.get(Snapshot, snap1_id) is not None
            assert session.get(Snapshot, snap3_id) is not None

        # Webhook ingestion tests: accepted -> coalesced -> duplicate -> out_of_order
        sha4 = "4" * 40
        sha5 = "5" * 40
        t_now = datetime.now(UTC)
        t_old = t_now - timedelta(minutes=15)

        with db.session_scope() as session:
            res_accept = ingest_github_webhook_event(
                session,
                delivery_id=f"d1-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": sha3,
                    "after": sha4,
                    "head_commit": {"id": sha4, "timestamp": t_now.isoformat()},
                    "repository": {
                        "full_name": f"repolens-it/{slug}",
                        "clone_url": "https://127.0.0.1/evil.git",
                    },
                },
                max_attempts=3,
            )
            assert res_accept.status == "accepted"
            assert res_accept.indexing_job_id is not None
            deliv1 = res_accept.delivery_id

            # Duplicate delivery ID
            res_dup = ingest_github_webhook_event(
                session,
                delivery_id=deliv1,
                event_type="push",
                raw_payload={"ref": "refs/heads/main"},
                max_attempts=3,
            )
            assert res_dup.status == "duplicate"
            assert res_dup.enqueue_job_id is None

            # Rapid successive push -> coalesced into the queued job
            res_coal = ingest_github_webhook_event(
                session,
                delivery_id=f"d2-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": sha4,
                    "after": sha5,
                    "head_commit": {
                        "id": sha5,
                        "timestamp": (t_now + timedelta(seconds=5)).isoformat(),
                    },
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
            )
            assert res_coal.status == "coalesced"
            assert res_coal.indexing_job_id == res_accept.indexing_job_id

            queued_job = get_job(session, res_accept.indexing_job_id)
            assert queued_job is not None
            assert queued_job.target_commit_sha == sha5
            assert queued_job.coalesced_count == 1

            # Out-of-order delayed push (older commit timestamp / historical sha1) -> out_of_order
            res_ooo = ingest_github_webhook_event(
                session,
                delivery_id=f"d3-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "0" * 40,
                    "after": sha1,
                    "head_commit": {"id": sha1, "timestamp": t_old.isoformat()},
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
            )
            assert res_ooo.status == "out_of_order"
            assert res_ooo.enqueue_job_id is None

            # Cancel the coalesced queued job and verify latest_snapshot_id remains snap3_id
            cancelled = request_job_cancellation(session, job_id=res_accept.indexing_job_id)
            assert cancelled.status == "cancelled"
            repo_after = get_repository(session, repo_id)
            assert repo_after is not None and repo_after.latest_snapshot_id == snap3_id
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_worker_retry_supersession_manual_preservation_and_concurrent_races() -> None:
    """Verify transactional retry/supersession/merge, manual full/historical preservation,
    stale recovery without uq_indexing_jobs_queued_repo crashes, and concurrent DB safety."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        slug = f"p5-race-{uuid.uuid4().hex[:8]}"
        with db.session_scope() as session:
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
            )
            repo.default_branch = "main"
            repo_id = repo.id

        # 1. Running auto job + queued webhook job: retryable failure supersedes cleanly (no 23505)
        with db.session_scope() as session:
            j1 = create_indexing_job(
                session, repository_id=repo_id, requested_ref="main", max_attempts=3
            )
            c1 = claim_job(session, job_id=j1.id, worker_id="w-race-1")
            assert c1 is not None and c1.attempt_token is not None
            j1_id, j1_tok = j1.id, c1.attempt_token

            wh1 = ingest_github_webhook_event(
                session,
                delivery_id=f"race-wh-1-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "1" * 40,
                    "after": "2" * 40,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
                remote_head_sha="2" * 40,
            )
            assert wh1.status == "accepted" and wh1.indexing_job_id is not None
            j2_id = wh1.indexing_job_id

        outcome = await db.run_in_session(
            lambda s: mark_job_failed_or_retry(
                s,
                job_id=j1_id,
                attempt_token=j1_tok,
                error_code="git_clone_timeout",
                error_message="Transient clone timeout",
                retryable=True,
                backoff_base_seconds=1.0,
            )
        )
        assert outcome == "failed"

        with db.session_scope() as session:
            j1_row = get_job(session, j1_id)
            j2_row = get_job(session, j2_id)
            assert j1_row is not None and j1_row.error_code == "superseded_by_queued_job"
            assert j2_row is not None and j2_row.status == "queued" and j2_row.coalesced_count == 1
            # Old attempt token remains fenced
            with pytest.raises(StaleAttemptError):
                mark_job_failed_or_retry(
                    session,
                    job_id=j1_id,
                    attempt_token=j1_tok,
                    error_code="late",
                    error_message="late",
                    retryable=False,
                    backoff_base_seconds=1.0,
                )

        # 2. Running manual FULL job + queued webhook AUTO job: stale recovery upgrades J2 to FULL
        with db.session_scope() as session:
            request_job_cancellation(session, job_id=j2_id)
            j_full = create_indexing_job(
                session,
                repository_id=repo_id,
                requested_ref="main",
                max_attempts=3,
                indexing_mode="full",
                trigger_source="manual",
            )
            c_full = claim_job(session, job_id=j_full.id, worker_id="w-full-stale")
            assert c_full is not None
            j_full_id = j_full.id
            j_full.heartbeat_at = utcnow() - timedelta(minutes=10)

            wh2 = ingest_github_webhook_event(
                session,
                delivery_id=f"race-wh-2-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "2" * 40,
                    "after": "3" * 40,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
                remote_head_sha="3" * 40,
            )
            assert wh2.status == "accepted" and wh2.indexing_job_id is not None
            j_wh2_id = wh2.indexing_job_id

        recovered = await db.run_in_session(
            lambda s: recover_stale_jobs(
                s, stale_before=utcnow() - timedelta(seconds=30), backoff_base_seconds=1.0
            )
        )
        assert any(jid == j_full_id and out == "failed" for jid, out in recovered)
        with db.session_scope() as session:
            j_full_after = get_job(session, j_full_id)
            j_wh2_after = get_job(session, j_wh2_id)
            assert (
                j_full_after is not None and j_full_after.error_code == "superseded_by_queued_job"
            )
            assert j_wh2_after is not None
            assert j_wh2_after.status == "queued"
            assert j_wh2_after.indexing_mode == "full"  # Preserved!
            assert j_wh2_after.coalesced_count == 1
            request_job_cancellation(session, job_id=j_wh2_id)

        # 3. Manual historical-ref job queued -> webhook for main does NOT overwrite requested_ref
        with db.session_scope() as session:
            j_hist = create_indexing_job(
                session,
                repository_id=repo_id,
                requested_ref="v1.0.0",
                max_attempts=3,
                indexing_mode="full",
                trigger_source="manual",
            )
            wh_hist = ingest_github_webhook_event(
                session,
                delivery_id=f"race-wh-hist-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "3" * 40,
                    "after": "4" * 40,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
                remote_head_sha="4" * 40,
            )
            assert wh_hist.status == "ignored"
            assert wh_hist.status_reason == "manual_ref_job_queued"
            j_hist_check = get_job(session, j_hist.id)
            assert j_hist_check is not None and j_hist_check.requested_ref == "v1.0.0"

            # Claim historical job, queue main webhook, then fail historical job -> retry_blocked
            c_hist = claim_job(session, job_id=j_hist.id, worker_id="w-hist")
            assert c_hist is not None and c_hist.attempt_token is not None
            wh_main = ingest_github_webhook_event(
                session,
                delivery_id=f"race-wh-main-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "3" * 40,
                    "after": "4" * 40,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=3,
                remote_head_sha="4" * 40,
            )
            assert wh_main.status == "accepted" and wh_main.indexing_job_id is not None
            hist_out = mark_job_failed_or_retry(
                session,
                job_id=j_hist.id,
                attempt_token=c_hist.attempt_token,
                error_code="git_clone_timeout",
                error_message="network reset",
                retryable=True,
                backoff_base_seconds=1.0,
            )
            assert hist_out == "failed"
            j_hist_done = get_job(session, j_hist.id)
            j_main_queued = get_job(session, wh_main.indexing_job_id)
            assert j_hist_done is not None
            assert j_hist_done.error_code == "retry_blocked_by_queued_job"
            assert j_main_queued is not None and j_main_queued.requested_ref == "main"
            request_job_cancellation(session, job_id=wh_main.indexing_job_id)

        # 4. Concurrent threads: failure + webhook arrival + manual reindex while a job is running
        with db.session_scope() as session:
            j_conc = create_indexing_job(
                session, repository_id=repo_id, requested_ref="main", max_attempts=3
            )
            c_conc = claim_job(session, job_id=j_conc.id, worker_id="w-conc")
            assert c_conc is not None and c_conc.attempt_token is not None
            conc_id, conc_tok = j_conc.id, c_conc.attempt_token

        def _t_fail() -> str:
            with db.session_scope() as session:
                return mark_job_failed_or_retry(
                    session,
                    job_id=conc_id,
                    attempt_token=conc_tok,
                    error_code="git_clone_failed",
                    error_message="transient",
                    retryable=True,
                    backoff_base_seconds=0.1,
                )

        def _t_webhook(idx: int) -> str:
            with db.session_scope() as session:
                res = ingest_github_webhook_event(
                    session,
                    delivery_id=f"conc-wh-{idx}-{uuid.uuid4().hex}",
                    event_type="push",
                    raw_payload={
                        "ref": "refs/heads/main",
                        "before": "4" * 40,
                        "after": "5" * 40,
                        "repository": {"full_name": f"repolens-it/{slug}"},
                    },
                    max_attempts=3,
                    remote_head_sha="5" * 40,
                )
                return res.status

        def _t_manual_reindex() -> str:
            try:
                with db.session_scope() as session:
                    create_indexing_job(
                        session,
                        repository_id=repo_id,
                        requested_ref="main",
                        max_attempts=3,
                        indexing_mode="auto",
                        trigger_source="manual",
                    )
                return "created"
            except ConflictError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_fail = pool.submit(_t_fail)
            f_wh1 = pool.submit(_t_webhook, 1)
            f_wh2 = pool.submit(_t_webhook, 2)
            f_man = pool.submit(_t_manual_reindex)
            fail_res = f_fail.result()
            wh1_res = f_wh1.result()
            wh2_res = f_wh2.result()
            man_res = f_man.result()

        assert fail_res in {"queued", "failed"}
        assert {wh1_res, wh2_res}.issubset({"accepted", "coalesced"})
        assert man_res == "indexing_already_active"
        with db.session_scope() as session:
            queued_cnt = int(
                session.scalar(
                    select(func.count(IndexingJob.id)).where(
                        IndexingJob.repository_id == repo_id,
                        IndexingJob.status == "queued",
                    )
                )
                or 0
            )
            assert queued_cnt == 1
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_webhook_ordering_remote_head_duplicates_redis_reconcile_and_target_sha(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-timestamp push ordering, branch reset/force-push, remote head check,
    concurrent duplicate deliveries, Redis failure reconciliation, and target_commit_sha."""
    settings = Settings(
        _env_file=None,
        env="test",
        github_webhook_secret=SecretStr("wh-int-secret"),
        worker_reconcile_interval_seconds=1.1,
    )
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    queue = RedisJobQueue(settings.redis_url.get_secret_value())
    try:
        repo_dir = tmp_path / "target_sha_repo"
        sha_c1 = _git_commit_files(
            repo_dir, {"app.py": "def ver():\n    return 1\n"}, message="c1", init=True
        )
        sha_c2 = _git_commit_files(repo_dir, {"app.py": "def ver():\n    return 2\n"}, message="c2")
        sha_c3 = _git_commit_files(repo_dir, {"app.py": "def ver():\n    return 3\n"}, message="c3")

        slug = f"p5-ord-{uuid.uuid4().hex[:8]}"
        with db.session_scope() as session:
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
            )
            repo.default_branch = "main"
            repo_id = repo.id

        # 1. Target commit pinning: remote main is at C3, job targets C2 -> publishes C2
        with db.session_scope() as session:
            job_c2 = create_indexing_job(
                session,
                repository_id=repo_id,
                requested_ref="main",
                target_commit_sha=sha_c2,
                trigger_source="webhook",
                max_attempts=2,
            )
            claimed_c2 = claim_job(session, job_id=job_c2.id, worker_id="w-sha")
            assert claimed_c2 is not None and claimed_c2.attempt_token is not None
            j_c2_id, j_c2_tok = claimed_c2.id, claimed_c2.attempt_token

        cloner = GitCloner()
        pipe = IndexingPipeline(
            settings=settings,
            db=db,
            clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
                repo_dir, ws, branch_or_ref=ref, cancel_check=cc
            ),
        )
        res_c2 = await pipe.execute_claimed_job(j_c2_id, attempt_token=j_c2_tok)
        assert res_c2.final_status == "completed" and res_c2.snapshot_id is not None
        with db.session_scope() as session:
            snap_c2 = session.get(Snapshot, res_c2.snapshot_id)
            job_c2_row = get_job(session, j_c2_id)
            assert snap_c2 is not None and snap_c2.commit_sha == sha_c2
            assert snap_c2.branch_or_ref == "main"
            assert job_c2_row is not None and job_c2_row.resolved_commit_sha == sha_c2
            assert job_c2_row.target_commit_sha == sha_c2

        # 2. Older commit timestamp (rebase/clock skew) is NOT rejected as out_of_order
        old_ts = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with db.session_scope() as session:
            rebased_res = ingest_github_webhook_event(
                session,
                delivery_id=f"ts-old-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": sha_c2,
                    "after": sha_c3,
                    "head_commit": {"id": sha_c3, "timestamp": old_ts},
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=2,
                remote_head_sha=sha_c3,
            )
            assert rebased_res.status == "accepted" and rebased_res.indexing_job_id is not None
            request_job_cancellation(session, job_id=rebased_res.indexing_job_id)

        # 3. Remote head check marks delayed delivery stale, while force-push reset to C1 succeeds
        with db.session_scope() as session:
            delayed_res = ingest_github_webhook_event(
                session,
                delivery_id=f"delayed-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": "0" * 40,
                    "after": sha_c1,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=2,
                remote_head_sha=sha_c3,
            )
            assert delayed_res.status == "out_of_order"
            assert delayed_res.status_reason == "superseded_by_remote_head"

            reset_res = ingest_github_webhook_event(
                session,
                delivery_id=f"reset-{uuid.uuid4().hex}",
                event_type="push",
                raw_payload={
                    "ref": "refs/heads/main",
                    "before": sha_c3,
                    "after": sha_c1,
                    "repository": {"full_name": f"repolens-it/{slug}"},
                },
                max_attempts=2,
                remote_head_sha=sha_c1,
            )
            assert reset_res.status == "accepted" and reset_res.indexing_job_id is not None
            request_job_cancellation(session, job_id=reset_res.indexing_job_id)

        # 4. Concurrent duplicate delivery_id handling returns clean duplicate without 500
        dup_push_id = f"conc-dup-push-{uuid.uuid4().hex}"

        def _send_dup_push() -> str:
            with db.session_scope() as session:
                res = ingest_github_webhook_event(
                    session,
                    delivery_id=dup_push_id,
                    event_type="push",
                    raw_payload={
                        "ref": "refs/heads/main",
                        "before": sha_c2,
                        "after": sha_c3,
                        "repository": {"full_name": f"repolens-it/{slug}"},
                    },
                    max_attempts=2,
                    remote_head_sha=sha_c3,
                )
                return res.status

        with ThreadPoolExecutor(max_workers=4) as pool:
            dup_statuses = list(pool.map(lambda _i: _send_dup_push(), range(4)))
        assert dup_statuses.count("accepted") == 1
        assert dup_statuses.count("duplicate") == 3
        with db.session_scope() as session:
            deliv_row = session.scalar(
                select(WebhookDelivery).where(WebhookDelivery.delivery_id == dup_push_id)
            )
            assert deliv_row is not None and deliv_row.indexing_job_id is not None
            request_job_cancellation(session, job_id=deliv_row.indexing_job_id)

        # 5. Redis failure after PostgreSQL commit + eventual maintenance reconciliation
        app = create_app(settings)
        failing_queue = MagicMock()
        failing_queue.ensure_consumer_group = AsyncMock(
            side_effect=RedisConnectionError("redis down")
        )
        failing_queue.enqueue_job = AsyncMock()
        app.dependency_overrides[get_database] = lambda: db
        app.dependency_overrides[get_job_queue] = lambda: failing_queue
        monkeypatch.setattr(
            "repolens_api.api.routes.webhooks.resolve_remote_branch_head_for_webhook",
            lambda _r, _b: sha_c3,
        )
        payload_bytes = json.dumps(
            {
                "ref": "refs/heads/main",
                "before": sha_c2,
                "after": sha_c3,
                "repository": {"full_name": f"repolens-it/{slug}"},
            }
        ).encode("utf-8")
        sig = "sha256=" + hmac.new(b"wh-int-secret", payload_bytes, hashlib.sha256).hexdigest()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            wh_http = await c.post(
                "/api/v1/webhooks/github",
                content=payload_bytes,
                headers={
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": f"redis-fail-{uuid.uuid4().hex}",
                    "X-Hub-Signature-256": sig,
                },
            )
            assert wh_http.status_code == 202
            wh_body = wh_http.json()
            assert wh_body["queue_dispatched"] is False
            reconcile_job_id = uuid.UUID(wh_body["indexing_job_id"])

        with db.session_scope() as session:
            session.execute(
                text("UPDATE indexing_jobs SET updated_at = :ts WHERE id = :jid"),
                {"ts": utcnow() - timedelta(seconds=10), "jid": reconcile_job_id},
            )

        await queue.ensure_consumer_group()
        runner = IndexingWorkerRunner(settings=settings, db=db, queue=queue)
        await runner.run_once_maintenance()
        claimed_rec = await db.run_in_session(
            lambda s: claim_job(s, job_id=reconcile_job_id, worker_id="w-reconcile")
        )
        assert claimed_rec is not None and claimed_rec.attempt_token is not None
        res_c3 = await pipe.execute_claimed_job(
            reconcile_job_id, attempt_token=claimed_rec.attempt_token
        )
        assert res_c3.final_status == "completed" and res_c3.snapshot_id is not None
    finally:
        await queue.aclose()
        db.dispose()


@pytest.mark.asyncio
async def test_incremental_compatibility_invalidation_and_concurrent_retention_pinning(
    tmp_path: Path,
) -> None:
    """Verify same-commit no-change invalidation on config changes and concurrent retention
    cleanup + snapshot pinning + indexing/embedding safety."""
    base_settings = Settings(
        embedding_provider="deterministic_test",
        snapshot_retention_count=5,
        snapshot_retention_max_age_days=0,
    )
    _alembic_upgrade_head(base_settings.sqlalchemy_database_url())
    db = Database(
        base_settings.sqlalchemy_database_url(),
        connect_timeout_seconds=base_settings.db_connect_timeout_seconds,
    )
    try:
        repo_dir = tmp_path / "compat_repo"
        _git_commit_files(
            repo_dir,
            {"app.py": "def stable():\n    return 1\n"},
            message="v1",
            init=True,
        )
        slug = f"p5-compat-{uuid.uuid4().hex[:8]}"
        with db.session_scope() as session:
            repo = upsert_repository(
                session,
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
            )
            repo_id = repo.id

        # 1. Baseline index, then same-commit with changed eligibility setting -> full rebuild
        _, snap1_id, s1 = await _run_job(db, base_settings, repo_dir, repo_id=repo_id, mode="auto")
        assert s1 == "completed" and snap1_id is not None

        changed_settings = Settings(
            embedding_provider="deterministic_test",
            max_file_size_bytes=256 * 1024,
            snapshot_retention_count=5,
            snapshot_retention_max_age_days=0,
        )
        j_compat, snap2_id, s2 = await _run_job(
            db, changed_settings, repo_dir, repo_id=repo_id, mode="auto"
        )
        assert s2 == "completed" and snap2_id is not None and snap2_id != snap1_id
        with db.session_scope() as session:
            j_compat_row = get_job(session, j_compat)
            assert j_compat_row is not None
            assert j_compat_row.indexing_mode == "full"
            assert j_compat_row.fallback_reason == "incompatible_indexing_config"

        # 2. Add v2 commit and test concurrent retention cleanup, pinning, and embedding job
        _git_commit_files(
            repo_dir,
            {"app.py": "def stable():\n    return 2\n"},
            message="v2",
        )
        _, snap3_id, s3 = await _run_job(
            db, changed_settings, repo_dir, repo_id=repo_id, mode="auto"
        )
        assert s3 == "completed" and snap3_id is not None

        # Pin snap1_id and hold an active embedding job on snap2_id while concurrent cleanup runs
        with db.session_scope() as session:
            set_snapshot_retention_protection(
                session, repository_id=repo_id, snapshot_id=snap1_id, protected=True
            )
            ejob = create_embedding_job(
                session,
                repository_id=repo_id,
                snapshot_id=snap2_id,
                model_name=changed_settings.embedding_model,
                dimensions=changed_settings.embedding_dimensions,
                config_version=changed_settings.embedding_config_version,
                max_attempts=2,
            )
            ejob_id = ejob.id

        def _cleanup_worker() -> list[uuid.UUID]:
            with db.session_scope() as session:
                res = cleanup_repository_snapshots(
                    session, repository_id=repo_id, retention_count=1, max_age_days=0
                )
                return res.preserved_snapshot_ids

        def _pin_toggle_worker() -> None:
            with db.session_scope() as session:
                set_snapshot_retention_protection(
                    session, repository_id=repo_id, snapshot_id=snap1_id, protected=True
                )

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_c1 = pool.submit(_cleanup_worker)
            f_c2 = pool.submit(_cleanup_worker)
            f_pin = pool.submit(_pin_toggle_worker)
            p1 = f_c1.result()
            p2 = f_c2.result()
            f_pin.result()

        for preserved in (p1, p2):
            assert snap1_id in preserved
            assert snap2_id in preserved
            assert snap3_id in preserved

        # Finish embedding job on snap2_id; subsequent cleanup prunes unpinned snap2_id cleanly
        with db.session_scope() as session:
            request_embedding_job_cancellation(session, job_id=ejob_id)
            cleanup_after = cleanup_repository_snapshots(
                session, repository_id=repo_id, retention_count=1, max_age_days=0
            )
            assert snap2_id in cleanup_after.deleted_snapshot_ids
            assert snap1_id in cleanup_after.preserved_snapshot_ids
            assert snap3_id in cleanup_after.preserved_snapshot_ids
    finally:
        db.dispose()
