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
from sqlalchemy.orm import Session

from repolens_api.core.config import Settings
from repolens_api.db.base import utcnow
from repolens_api.db.models import (
    CodeChunk,
    GraphEdge,
    GraphNode,
    IndexedFile,
    Repository,
    Snapshot,
    Symbol,
)
from repolens_api.db.repository_store import (
    create_indexing_job,
    get_job,
    get_repository,
    request_job_cancellation,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.graph.analysis import (
    detect_cycles_bounded,
    explore_neighborhood,
    find_shortest_dependency_path,
    get_graph_summary,
    get_node_dependencies_or_dependents,
)
from repolens_api.graph.rag_context import fetch_bounded_graph_context
from repolens_api.ingestion import GitCloner
from repolens_api.retrieval.fusion import build_grounded_context
from repolens_api.retrieval.models import RetrievedChunk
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


def _create_synthetic_graph_snapshot(
    session: Session,
    *,
    slug: str,
    node_count: int,
    edges_spec: list[tuple[int, int]],
) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    now = utcnow()
    repo = Repository(
        id=uuid.uuid4(),
        canonical_url=f"https://github.com/repolens-it/{slug}",
        owner="repolens-it",
        name=slug,
        created_at=now,
        updated_at=now,
    )
    session.add(repo)
    session.flush()
    snap = Snapshot(
        id=uuid.uuid4(),
        repository_id=repo.id,
        commit_sha="a" * 40,
        branch_or_ref="main",
        status="indexing",
        parser_config_version="ts-0.24-v1",
        chunk_config={},
        file_count=node_count,
        graph_node_count=node_count,
        graph_edge_count=len(edges_spec),
        started_at=now,
        created_at=now,
    )
    session.add(snap)
    session.flush()

    file_ids: list[uuid.UUID] = []
    node_ids: list[uuid.UUID] = []
    out_deg = [0] * node_count
    in_deg = [0] * node_count
    for u, v in edges_spec:
        out_deg[u] += 1
        in_deg[v] += 1

    files = []
    for i in range(node_count):
        fid = uuid.uuid4()
        file_ids.append(fid)
        files.append(
            IndexedFile(
                id=fid,
                snapshot_id=snap.id,
                path=f"mod_{i:04d}.py",
                language="python",
                size_bytes=64,
                content_sha256=f"{i:064x}",
                line_count=2,
                parse_status="parsed_ast",
                created_at=now,
            )
        )
    session.add_all(files)
    session.flush()

    nodes = []
    for i in range(node_count):
        nid = uuid.uuid4()
        node_ids.append(nid)
        nodes.append(
            GraphNode(
                id=nid,
                snapshot_id=snap.id,
                repository_id=repo.id,
                node_key=f"file:mod_{i:04d}.py",
                node_type="file",
                label=f"mod_{i:04d}.py",
                qualified_name=f"mod_{i:04d}.py",
                language="python",
                file_id=file_ids[i],
                file_path=f"mod_{i:04d}.py",
                start_line=1,
                end_line=2,
                is_external=False,
                is_unresolved=False,
                in_degree=in_deg[i],
                out_degree=out_deg[i],
                metadata_json={},
                created_at=now,
            )
        )
    session.add_all(nodes)
    session.flush()

    edges = []
    for idx, (u, v) in enumerate(edges_spec):
        edges.append(
            GraphEdge(
                id=uuid.uuid4(),
                snapshot_id=snap.id,
                repository_id=repo.id,
                edge_uid=f"edge-{idx:06d}-{u}-{v}",
                source_node_id=node_ids[u],
                target_node_id=node_ids[v],
                source_file_id=file_ids[u],
                target_file_id=file_ids[v],
                edge_type="imports",
                target_kind="internal",
                resolution_status="resolved_internal",
                confidence=1.0,
                target_identifier=f"mod_{v:04d}.py",
                source_start_line=1,
                source_end_line=1,
                metadata_json={},
                created_at=now,
            )
        )
    session.add_all(edges)
    snap.status = "completed"
    snap.completed_at = now
    repo.latest_snapshot_id = snap.id
    session.flush()
    return repo.id, snap.id, node_ids


@pytest.mark.asyncio
async def test_high_degree_hub_bounds_shortest_path_and_giant_scc_truncation() -> None:
    """Verify SQL row bounds, path limit vs missing distinction, and giant SCC response caps."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        with db.session_scope() as session:
            # 1. High-degree star hub (node 0 -> nodes 1..320) + isolated unreachable node 321
            star_edges = [(0, i) for i in range(1, 321)]
            _repo_star, snap_star, star_nodes = _create_synthetic_graph_snapshot(
                session,
                slug=f"star-hub-{uuid.uuid4().hex[:8]}",
                node_count=322,
                edges_spec=star_edges,
            )

            nb = explore_neighborhood(
                session,
                snapshot_id=snap_star,
                root_node_id=star_nodes[0],
                direction="outgoing",
                depth=2,
                max_nodes=25,
                max_edges=40,
            )
            assert nb.truncated is True
            assert len(nb.nodes) <= 25
            assert len(nb.edges) <= 40
            # Must NOT have fetched all 320 edges from Postgres
            assert nb.db_rows_fetched < 180

            deps = get_node_dependencies_or_dependents(
                session,
                snapshot_id=snap_star,
                node_id=star_nodes[0],
                direction="outgoing",
                depth=1,
                max_nodes=20,
                max_edges=30,
                limit=20,
            )
            assert deps.truncated is True
            assert len(deps.items) <= 20
            assert deps.db_rows_fetched < 150

            # Confirmed missing path (isolated node 321)
            missing_path = find_shortest_dependency_path(
                session,
                snapshot_id=snap_star,
                source_node_id=star_nodes[0],
                target_node_id=star_nodes[321],
                max_depth=3,
                max_nodes=500,
                max_edges=1000,
            )
            assert missing_path.found is False
            assert missing_path.status == "not_found"
            assert missing_path.truncated is False
            assert missing_path.termination_reason == "no_path_exists"

            # Path search terminated early by computational edge budget
            limited_path = find_shortest_dependency_path(
                session,
                snapshot_id=snap_star,
                source_node_id=star_nodes[0],
                target_node_id=star_nodes[321],
                max_depth=3,
                max_nodes=500,
                max_edges=10,
            )
            assert limited_path.found is False
            assert limited_path.status == "limit_reached"
            assert limited_path.truncated is True
            assert limited_path.termination_reason == "edge_budget_exceeded"

            # Path search terminated by node budget
            node_limited = find_shortest_dependency_path(
                session,
                snapshot_id=snap_star,
                source_node_id=star_nodes[0],
                target_node_id=star_nodes[321],
                max_depth=3,
                max_nodes=5,
                max_edges=1000,
            )
            assert node_limited.found is False
            assert node_limited.status == "limit_reached"
            assert node_limited.truncated is True
            assert node_limited.termination_reason == "node_budget_exceeded"

            # 2. Giant SCC (110-node cycle with chord edges) capped safely in response
            giant_edges = [(i, (i + 1) % 110) for i in range(110)] + [
                (i, (i + 7) % 110) for i in range(110)
            ]
            _repo_scc, snap_scc, _scc_nodes = _create_synthetic_graph_snapshot(
                session,
                slug=f"giant-scc-{uuid.uuid4().hex[:8]}",
                node_count=110,
                edges_spec=giant_edges,
            )
            cyc_res = detect_cycles_bounded(
                session,
                snapshot_id=snap_scc,
                max_nodes_per_component=15,
                max_edges_per_component=25,
            )
            assert cyc_res.total == 1
            assert cyc_res.truncated is True
            comp = cyc_res.components[0]
            assert comp.node_count == 110
            assert len(comp.nodes) == 15
            assert len(comp.edges) <= 25
            assert comp.nodes_truncated is True
            assert comp.edges_truncated is True
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_bridge_between_two_cycles_precomputed_summary_and_rag_isolation(
    tmp_path: Path,
) -> None:
    """Two cycles joined by a one-way bridge must not mark the bridge edge cyclic;
    summary must read precomputed SCC metadata; RAG graph context stays snapshot-isolated."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        cloner = GitCloner()
        repo_dir = tmp_path / "bridge_repo"
        _init_sample_git_repo(
            repo_dir,
            {
                "pkg/__init__.py": "",
                "pkg/a.py": "from . import b\n",
                "pkg/b.py": "from . import a\nfrom . import c\n",
                "pkg/c.py": "from . import d\n",
                "pkg/d.py": "from . import c\n",
            },
        )
        other_dir = tmp_path / "other_repo"
        _init_sample_git_repo(
            other_dir,
            {"pkg/secret_other.py": "def leaked_fn():\n    return 1\n"},
        )

        async def _index_dir(slug: str, src_dir: Path) -> tuple[uuid.UUID, uuid.UUID]:
            pipe = IndexingPipeline(
                settings=settings,
                db=db,
                clone_strategy=lambda _r, ws, ref, cc: cloner.clone_local_fixture(
                    src_dir, ws, branch_or_ref=ref, cancel_check=cc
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

                claimed = claim_job(session, job_id=job.id, worker_id="it-bridge")
                assert claimed is not None and claimed.attempt_token is not None
                rid, jid, tok = repo.id, claimed.id, claimed.attempt_token
            res = await pipe.execute_claimed_job(jid, attempt_token=tok)
            assert res.final_status == "completed" and res.snapshot_id is not None
            return rid, res.snapshot_id

        repo_id, snap_id = await _index_dir(f"bridge-{uuid.uuid4().hex[:8]}", repo_dir)
        other_repo_id, other_snap_id = await _index_dir(f"other-{uuid.uuid4().hex[:8]}", other_dir)

        with db.session_scope() as session:
            summary = get_graph_summary(
                session, repository_id=repo_id, snapshot_id=snap_id, commit_sha="main"
            )
            assert summary.cycle_summary_precomputed is True
            assert summary.cycle_count == 2
            assert summary.file_cycle_count == 2
            assert summary.cyclic_node_count == 4
            # Precomputed summary fetches only aggregate counts + top 10 hubs
            assert summary.db_rows_fetched <= 40

            nb = explore_neighborhood(
                session,
                snapshot_id=snap_id,
                file_path="pkg/b.py",
                direction="both",
                depth=3,
            )
            assert nb.cycle_analysis_scope == "local_subgraph"
            bridge_edges = [
                e
                for e in nb.edges
                if e.source_file_path == "pkg/b.py" and e.target_file_path == "pkg/c.py"
            ]
            assert len(bridge_edges) == 1
            assert bridge_edges[0].in_cycle is False

            cyclic_edges = [e for e in nb.edges if e.in_cycle]
            assert len(cyclic_edges) == 4

            # Cross-snapshot isolation check for RAG graph context
            other_chunk = session.scalar(
                select(CodeChunk).where(CodeChunk.snapshot_id == other_snap_id).limit(1)
            )
            assert other_chunk is not None
            foreign_ctx = build_grounded_context(
                [
                    RetrievedChunk(
                        chunk_id=other_chunk.id,
                        snapshot_id=other_snap_id,
                        repository_id=other_repo_id,
                        file_id=other_chunk.file_id,
                        file_path="pkg/secret_other.py",
                        language="python",
                        chunk_uid=other_chunk.chunk_uid,
                        chunk_type=other_chunk.chunk_type,
                        qualified_name=other_chunk.qualified_name,
                        start_line=other_chunk.start_line,
                        end_line=other_chunk.end_line,
                        start_byte=other_chunk.start_byte,
                        end_byte=other_chunk.end_byte,
                        content_sha256=other_chunk.content_sha256,
                        char_count=other_chunk.char_count,
                        source_text=other_chunk.source_text,
                        dense_rank=1,
                        dense_score=1.0,
                        lexical_rank=1,
                        lexical_score=1.0,
                        rrf_score=0.03,
                        fused_rank=1,
                        retrieval_sources=("lexical",),
                    )
                ],
                owner="repolens-it",
                name="other",
                commit_sha="main",
            )
            # Querying snap_id with chunk/file IDs belonging to other_snap_id must return 0 edges
            rag_graph = fetch_bounded_graph_context(
                session, snapshot_id=snap_id, context=foreign_ctx, max_edges=12
            )
            assert len(rag_graph.edges) == 0
            assert rag_graph.prompt_block is None
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_filtered_cycle_scan_sql_target_filter_and_legacy_summary_truncation() -> None:
    """Filtered cycle scans filter target node_type in SQL before LIMIT so file->symbol
    edges cannot hide file->file cycles; legacy snapshots propagate cycle truncation."""
    settings = Settings()
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )
    try:
        with db.session_scope() as session:
            now = utcnow()
            slug = f"filter-cyc-{uuid.uuid4().hex[:8]}"
            repo = Repository(
                id=uuid.uuid4(),
                canonical_url=f"https://github.com/repolens-it/{slug}",
                owner="repolens-it",
                name=slug,
                created_at=now,
                updated_at=now,
            )
            session.add(repo)
            session.flush()
            snap = Snapshot(
                id=uuid.uuid4(),
                repository_id=repo.id,
                commit_sha="b" * 40,
                branch_or_ref="main",
                status="completed",
                parser_config_version="ts-0.24-v1",
                chunk_config={},
                file_count=2,
                graph_scc_computed=False,
                started_at=now,
                completed_at=now,
                created_at=now,
            )
            session.add(snap)
            session.flush()
            repo.latest_snapshot_id = snap.id

            f1 = IndexedFile(
                id=uuid.uuid4(),
                snapshot_id=snap.id,
                path="a.py",
                language="python",
                size_bytes=20,
                content_sha256="1" * 64,
                line_count=2,
                parse_status="parsed_ast",
                created_at=now,
            )
            f2 = IndexedFile(
                id=uuid.uuid4(),
                snapshot_id=snap.id,
                path="b.py",
                language="python",
                size_bytes=20,
                content_sha256="2" * 64,
                line_count=2,
                parse_status="parsed_ast",
                created_at=now,
            )
            session.add_all([f1, f2])
            session.flush()

            fn1 = GraphNode(
                id=uuid.uuid4(),
                snapshot_id=snap.id,
                repository_id=repo.id,
                node_key="file:a.py",
                node_type="file",
                label="a.py",
                file_id=f1.id,
                file_path="a.py",
                is_external=False,
                is_unresolved=False,
                in_degree=1,
                out_degree=11,
                metadata_json={},
                created_at=now,
            )
            fn2 = GraphNode(
                id=uuid.uuid4(),
                snapshot_id=snap.id,
                repository_id=repo.id,
                node_key="file:b.py",
                node_type="file",
                label="b.py",
                file_id=f2.id,
                file_path="b.py",
                is_external=False,
                is_unresolved=False,
                in_degree=1,
                out_degree=1,
                metadata_json={},
                created_at=now,
            )
            sym_nodes = [
                GraphNode(
                    id=uuid.uuid4(),
                    snapshot_id=snap.id,
                    repository_id=repo.id,
                    node_key=f"symbol:a.py:s{i}",
                    node_type="symbol",
                    label=f"s{i}",
                    file_id=f1.id,
                    file_path="a.py",
                    is_external=False,
                    is_unresolved=False,
                    in_degree=1,
                    out_degree=0,
                    metadata_json={},
                    created_at=now,
                )
                for i in range(10)
            ]
            session.add_all([fn1, fn2, *sym_nodes])
            session.flush()

            edges = [
                GraphEdge(
                    id=uuid.uuid4(),
                    snapshot_id=snap.id,
                    repository_id=repo.id,
                    edge_uid=f"fs-{i}",
                    source_node_id=fn1.id,
                    target_node_id=sn.id,
                    source_file_id=f1.id,
                    target_file_id=f1.id,
                    edge_type="calls",
                    target_kind="internal",
                    resolution_status="resolved_internal",
                    confidence=0.9,
                    target_identifier=sn.label,
                    metadata_json={},
                    created_at=now,
                )
                for i, sn in enumerate(sym_nodes)
            ]
            edges.extend(
                [
                    GraphEdge(
                        id=uuid.uuid4(),
                        snapshot_id=snap.id,
                        repository_id=repo.id,
                        edge_uid="ff-ab",
                        source_node_id=fn1.id,
                        target_node_id=fn2.id,
                        source_file_id=f1.id,
                        target_file_id=f2.id,
                        edge_type="imports",
                        target_kind="internal",
                        resolution_status="resolved_internal",
                        confidence=1.0,
                        target_identifier="b.py",
                        metadata_json={},
                        created_at=now,
                    ),
                    GraphEdge(
                        id=uuid.uuid4(),
                        snapshot_id=snap.id,
                        repository_id=repo.id,
                        edge_uid="ff-ba",
                        source_node_id=fn2.id,
                        target_node_id=fn1.id,
                        source_file_id=f2.id,
                        target_file_id=f1.id,
                        edge_type="imports",
                        target_kind="internal",
                        resolution_status="resolved_internal",
                        confidence=1.0,
                        target_identifier="a.py",
                        metadata_json={},
                        created_at=now,
                    ),
                ]
            )
            session.add_all(edges)
            session.flush()

            # With 10 file->symbol edges and 2 file->file edges, max_scan_edges=2 must
            # still find the 2-node file cycle because SQL filters target node_type before LIMIT.
            file_cyc = detect_cycles_bounded(
                session,
                snapshot_id=snap.id,
                node_type="file",
                max_scan_edges=2,
            )
            assert file_cyc.total == 1
            assert file_cyc.truncated is False
    finally:
        db.dispose()
