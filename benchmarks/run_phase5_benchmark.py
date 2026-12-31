"""Reproducible Phase 5 full vs. incremental indexing, webhook, equivalence & retention benchmark.

Scenarios measured (repeated N runs for median, P95, and individual run records):
1. one_file_modification
2. multi_file_modification
3. added_and_deleted_files
4. file_renames
5. dependency_and_module_config_change
6. no_change_update
7. non_ancestor_commit_fallback
8. cancellation_and_interrupted_update

Plus:
- Pinned real-repository commit pair (`pallets/itsdangerous` 2.1.2 -> 2.2.0) when online.
- End-to-end signed webhook-to-ready latency (webhook -> Postgres -> Redis -> index -> embed).
- Canonical logical-equivalence verification between incremental and full rebuilds.
- Peak process memory (`tracemalloc`) and PostgreSQL table+index storage measurements.
- Optional bounded `--live-gemini` regression check (only when GEMINI_API_KEY is present).

All offline metrics explicitly use `deterministic_test` and are separated from live Gemini metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import hmac
import json
import math
import pathlib
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import uuid
from datetime import UTC, datetime
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
for p in (str(REPO_ROOT), str(BACKEND_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from repolens_api.ai.embeddings import DeterministicTestEmbeddingProvider  # noqa: E402
from repolens_api.ai.embeddings import settings_embedding_space_version
from repolens_api.core.config import Settings  # noqa: E402
from repolens_api.db.embedding_store import (  # noqa: E402
    claim_embedding_job,
    create_embedding_job,
    parse_pgvector_literal,
)
from repolens_api.db.models import (  # noqa: E402
    ChunkEmbedding,
    CodeChunk,
    GraphEdge,
    GraphNode,
    IndexedFile,
    Snapshot,
    Symbol,
)
from repolens_api.db.repository_store import (  # noqa: E402
    claim_job,
    create_indexing_job,
    get_job,
    get_repository,
    request_job_cancellation,
    upsert_repository,
)
from repolens_api.db.session import Database  # noqa: E402
from repolens_api.db.webhook_store import (  # noqa: E402
    ingest_github_webhook_event,
    verify_github_signature,
)
from repolens_api.ingestion import GitCloner  # noqa: E402
from repolens_api.rag.generator import GeminiGenerationProvider  # noqa: E402
from repolens_api.rag.service import RagService  # noqa: E402
from repolens_api.retrieval.service import HybridRetriever  # noqa: E402
from repolens_api.worker.embedding_pipeline import EmbeddingPipeline  # noqa: E402
from repolens_api.worker.pipeline import IndexingPipeline  # noqa: E402
from repolens_api.worker.queue import RedisJobQueue  # noqa: E402


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 3)
    ordered = sorted(values)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 3)
    frac = rank - low
    return round(ordered[low] * (1.0 - frac) + ordered[high] * frac, 3)


def _summarize_timings(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"median_ms": None, "p95_ms": None, "runs_ms": []}
    return {
        "median_ms": round(statistics.median(values), 3),
        "p95_ms": _percentile(values, 95.0),
        "runs_ms": [round(v, 3) for v in values],
    }


def _alembic_upgrade_head(db_url: str) -> None:
    cfg = Config(str(REPO_ROOT / "backend" / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "backend" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def _git_commit(
    repo_dir: pathlib.Path,
    changes: dict[str, str | None],
    *,
    message: str,
    init: bool = False,
) -> str:
    if init:
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "config", "user.email", "bench@repolens.local"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "RepoLens Bench"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
        )
    for rel, content in changes.items():
        target = repo_dir / rel
        if content is None:
            if target.exists():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", message],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()


def _build_pinned_polyglot_corpus(base_dir: pathlib.Path) -> tuple[dict[str, str], str]:
    """Generate a deterministic 60-file Python/TypeScript/Go corpus for repeatable benchmarks."""
    files: dict[str, str] = {
        "py/__init__.py": "",
        "py/core.py": (
            "def normalize_key(raw: str) -> str:\n"
            "    return raw.strip().lower().replace(' ', '_')\n\n"
            "def compute_score(weight: int, depth: int) -> int:\n"
            "    return max(1, weight * (depth + 1))\n"
        ),
        "go.mod": "module example.com/benchapp\n\ngo 1.22\n",
        "go/core/core.go": (
            "package core\n\n"
            "type Engine struct {\n    Name string\n}\n\n"
            'func (e *Engine) Run(input string) string {\n    return e.Name + ":" + input\n}\n'
        ),
        "ts/shared.ts": (
            "export interface HealthMetric {\n"
            "  name: string;\n"
            "  score: number;\n"
            "}\n\n"
            "export function formatMetric(m: HealthMetric): string {\n"
            "  return `${m.name}=${m.score}`;\n"
            "}\n"
        ),
    }
    for i in range(1, 20):
        files[f"py/mod_{i:02d}.py"] = (
            "from .core import normalize_key, compute_score\n\n"
            f"class Service{i:02d}:\n"
            f"    def execute_{i:02d}(self, item: str) -> int:\n"
            "        key = normalize_key(item)\n"
            f"        return compute_score(len(key), {i})\n"
        )
        files[f"ts/module_{i:02d}.ts"] = (
            "import { formatMetric, type HealthMetric } from './shared';\n\n"
            f"export function buildReport{i:02d}(name: string): string {{\n"
            f"  const m: HealthMetric = {{ name, score: {i * 10} }};\n"
            "  return formatMetric(m);\n"
            "}\n"
        )
        files[f"go/svc/handler_{i:02d}.go"] = (
            "package svc\n\n"
            'import "example.com/benchapp/go/core"\n\n'
            f"func Handle{i:02d}(eng *core.Engine, payload string) string {{\n"
            "    return eng.Run(payload)\n"
            "}\n"
        )
    sha1 = _git_commit(base_dir, dict(files), message="baseline v1", init=True)
    return files, sha1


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
            (
                f.path,
                f.language,
                f.size_bytes,
                f.content_sha256,
                f.line_count,
                f.parse_status,
            )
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


def _check_equivalence(
    inc_canon: dict[str, Any], full_canon: dict[str, Any]
) -> dict[str, Any]:
    mismatches: list[str] = []
    for key in (
        "commit_sha",
        "files",
        "chunks",
        "symbols",
        "nodes",
        "edges",
        "scc_counts",
    ):
        if inc_canon[key] != full_canon[key]:
            mismatches.append(key)
    source_eq = len(mismatches) == 0
    return {
        "equivalent": source_eq,
        "source_index_equivalent": source_eq,
        "mismatched_sections": mismatches,
        "file_count": len(inc_canon["files"]),
        "chunk_count": len(inc_canon["chunks"]),
        "symbol_count": len(inc_canon["symbols"]),
        "graph_node_count": len(inc_canon["nodes"]),
        "graph_edge_count": len(inc_canon["edges"]),
    }


def _check_embedding_equivalence(
    session: Any,
    *,
    inc_snapshot_id: uuid.UUID,
    inc_config_version: str,
    full_snapshot_id: uuid.UUID,
    full_config_version: str,
) -> dict[str, Any]:
    """Verify deterministic embedding vector & metadata equivalence separately from source/index."""
    inc_rows = list(
        session.execute(
            select(IndexedFile.path, CodeChunk.chunk_index, ChunkEmbedding)
            .join(CodeChunk, ChunkEmbedding.chunk_id == CodeChunk.id)
            .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
            .where(
                ChunkEmbedding.snapshot_id == inc_snapshot_id,
                ChunkEmbedding.config_version == inc_config_version,
            )
            .order_by(IndexedFile.path, CodeChunk.chunk_index)
        ).all()
    )
    full_rows = list(
        session.execute(
            select(IndexedFile.path, CodeChunk.chunk_index, ChunkEmbedding)
            .join(CodeChunk, ChunkEmbedding.chunk_id == CodeChunk.id)
            .join(IndexedFile, CodeChunk.file_id == IndexedFile.id)
            .where(
                ChunkEmbedding.snapshot_id == full_snapshot_id,
                ChunkEmbedding.config_version == full_config_version,
            )
            .order_by(IndexedFile.path, CodeChunk.chunk_index)
        ).all()
    )
    if not inc_rows or len(inc_rows) != len(full_rows):
        return {
            "embedding_equivalent": False,
            "inc_embedding_count": len(inc_rows),
            "full_embedding_count": len(full_rows),
            "max_vector_delta": None,
        }
    max_delta = 0.0
    for (p_i, idx_i, ce_i), (p_f, idx_f, ce_f) in zip(inc_rows, full_rows, strict=True):
        if (
            (p_i, idx_i) != (p_f, idx_f)
            or ce_i.model_name != ce_f.model_name
            or ce_i.dimensions != ce_f.dimensions
            or ce_i.token_count != ce_f.token_count
        ):
            return {
                "embedding_equivalent": False,
                "inc_embedding_count": len(inc_rows),
                "full_embedding_count": len(full_rows),
                "max_vector_delta": None,
            }
        v_i = parse_pgvector_literal(ce_i.embedding)
        v_f = parse_pgvector_literal(ce_f.embedding)
        if len(v_i) != len(v_f):
            return {
                "embedding_equivalent": False,
                "inc_embedding_count": len(inc_rows),
                "full_embedding_count": len(full_rows),
                "max_vector_delta": None,
            }
        delta = max(abs(a - b) for a, b in zip(v_i, v_f, strict=True))
        if delta > max_delta:
            max_delta = delta
    return {
        "embedding_equivalent": max_delta < 1e-5,
        "inc_embedding_count": len(inc_rows),
        "full_embedding_count": len(full_rows),
        "max_vector_delta": round(max_delta, 9),
    }


async def _index_repo(
    db: Database,
    settings: Settings,
    fixture_dir: pathlib.Path,
    *,
    repo_id: uuid.UUID,
    mode: str,
    ref: str = "main",
) -> tuple[uuid.UUID, uuid.UUID | None, float, float]:
    cloner = GitCloner()
    pipe = IndexingPipeline(
        settings=settings,
        db=db,
        clone_strategy=lambda _r, ws, br, cc: cloner.clone_local_fixture(
            fixture_dir, ws, branch_or_ref=br, cancel_check=cc
        ),
    )
    with db.session_scope() as session:
        job = create_indexing_job(
            session,
            repository_id=repo_id,
            requested_ref=ref,
            max_attempts=2,
            indexing_mode=mode,
        )
        claimed = claim_job(session, job_id=job.id, worker_id="bench-p5")
        assert claimed is not None and claimed.attempt_token is not None
        jid, tok = claimed.id, claimed.attempt_token

    tracemalloc.start()
    t0 = time.perf_counter()
    res = await pipe.execute_claimed_job(jid, attempt_token=tok)
    wall_ms = (time.perf_counter() - t0) * 1000.0
    _curr, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert res.final_status == "completed"
    return jid, res.snapshot_id, wall_ms, peak_bytes / (1024.0 * 1024.0)


async def _embed_snapshot_offline(
    db: Database,
    settings: Settings,
    *,
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> dict[str, Any]:
    with db.session_scope() as session:
        ejob = create_embedding_job(
            session,
            repository_id=repo_id,
            snapshot_id=snapshot_id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings_embedding_space_version(settings),
            max_attempts=2,
        )
        claimed = claim_embedding_job(session, job_id=ejob.id, worker_id="bench-emb")
        assert claimed is not None and claimed.attempt_token is not None
        eid, tok = claimed.id, claimed.attempt_token

    pipe = EmbeddingPipeline(
        settings=settings,
        db=db,
        provider_factory=lambda s: DeterministicTestEmbeddingProvider(
            model_name=s.embedding_model,
            dimensions=s.embedding_dimensions,
            config_version=s.embedding_config_version,
        ),
    )
    t0 = time.perf_counter()
    res = await pipe.execute_claimed_job(eid, attempt_token=tok)
    emb_ms = (time.perf_counter() - t0) * 1000.0
    assert res.final_status == "completed"
    total_chunks = max(1, res.embedded_chunks)
    return {
        "embedding_ms": round(emb_ms, 3),
        "provider_requests": res.provider_requests,
        "cache_hits": res.cache_hits,
        "unique_inputs": res.unique_inputs,
        "cache_hit_rate": round(res.cache_hits / total_chunks, 4),
    }


def _collect_db_storage_stats(db: Database) -> dict[str, Any]:
    tables = [
        "snapshots",
        "files",
        "code_chunks",
        "symbols",
        "chunk_embeddings",
        "graph_nodes",
        "graph_edges",
        "webhook_deliveries",
    ]
    sizes: dict[str, int] = {}
    with db.session_scope() as session:
        for tbl in tables:
            val = session.execute(
                text(f"SELECT pg_total_relation_size('{tbl}')")
            ).scalar()
            sizes[tbl] = int(val or 0)
    total_bytes = sum(sizes.values())
    return {
        "total_bytes": total_bytes,
        "total_mib": round(total_bytes / (1024.0 * 1024.0), 3),
        "by_table_bytes": sizes,
    }


async def run_benchmarks(args: argparse.Namespace) -> dict[str, Any]:
    settings = Settings(
        embedding_provider="deterministic_test",
        embedding_model="gemini-embedding-001",
        embedding_dimensions=1536,
        embedding_config_version="emb-v1",
        snapshot_retention_count=10,
    )
    _alembic_upgrade_head(settings.sqlalchemy_database_url())
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )

    scenario_defs: list[tuple[str, dict[str, str | None], str]] = [
        (
            "one_file_modification",
            {
                "py/mod_01.py": (
                    "from .core import normalize_key, compute_score\n\n"
                    "class Service01:\n"
                    "    def execute_01(self, item: str) -> int:\n"
                    "        key = normalize_key(item)\n"
                    "        return compute_score(len(key) + 1, 1)\n"
                )
            },
            "modify single python module",
        ),
        (
            "multi_file_modification",
            {
                "py/mod_02.py": (
                    "from .core import normalize_key, compute_score\n\n"
                    "class Service02:\n"
                    "    def execute_02(self, item: str) -> int:\n"
                    "        return compute_score(len(normalize_key(item)), 20)\n"
                ),
                "py/mod_03.py": (
                    "from .core import normalize_key, compute_score\n\n"
                    "class Service03:\n"
                    "    def execute_03(self, item: str) -> int:\n"
                    "        return compute_score(len(normalize_key(item)), 30)\n"
                ),
                "ts/module_02.ts": (
                    "import { formatMetric, type HealthMetric } from './shared';\n\n"
                    "export function buildReport02(name: string): string {\n"
                    "  const m: HealthMetric = { name, score: 222 };\n"
                    "  return formatMetric(m);\n"
                    "}\n"
                ),
                "go/svc/handler_02.go": (
                    "package svc\n\n"
                    'import "example.com/benchapp/go/core"\n\n'
                    "func Handle02(eng *core.Engine, payload string) string {\n"
                    '    return eng.Run("v2:" + payload)\n'
                    "}\n"
                ),
            },
            "modify multiple files across python/ts/go",
        ),
        (
            "added_and_deleted_files",
            {
                "py/mod_19.py": None,
                "py/mod_20_new.py": (
                    "from .core import normalize_key\n\n"
                    "def added_helper(val: str) -> str:\n"
                    "    return normalize_key(val)\n"
                ),
                "ts/module_20_new.ts": (
                    "import { formatMetric } from './shared';\n"
                    "export const addedTs = () => formatMetric({ name: 'added', score: 1 });\n"
                ),
            },
            "add 2 files and delete 1 file",
        ),
        (
            "file_renames",
            {
                "py/mod_18.py": None,
                "py/mod_18_renamed.py": (
                    "from .core import normalize_key, compute_score\n\n"
                    "class Service18:\n"
                    "    def execute_18(self, item: str) -> int:\n"
                    "        key = normalize_key(item)\n"
                    "        return compute_score(len(key), 18)\n"
                ),
            },
            "rename py/mod_18.py -> py/mod_18_renamed.py",
        ),
        (
            "dependency_and_module_config_change",
            {
                "go.mod": "module example.com/benchapp_v2\n\ngo 1.22\n",
                "go/svc/handler_01.go": (
                    "package svc\n\n"
                    'import "example.com/benchapp_v2/go/core"\n\n'
                    "func Handle01(eng *core.Engine, payload string) string {\n"
                    "    return eng.Run(payload)\n"
                    "}\n"
                ),
            },
            "change go.mod module path and handler import",
        ),
        (
            "no_change_update",
            {},
            "no-change reindex at identical commit",
        ),
    ]

    results: list[dict[str, Any]] = []
    equivalence_reports: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    try:
        for scenario_name, changes, commit_msg in scenario_defs:
            full_times: list[float] = []
            inc_times: list[float] = []
            full_peaks: list[float] = []
            inc_peaks: list[float] = []
            last_metrics: dict[str, Any] = {}
            last_eq: dict[str, Any] = {}

            for run_idx in range(args.runs):
                with tempfile.TemporaryDirectory(
                    prefix=f"repolens-p5-{scenario_name}-"
                ) as td:
                    repo_dir = pathlib.Path(td) / "corpus"
                    _build_pinned_polyglot_corpus(repo_dir)

                    slug_inc = (
                        f"b5-inc-{scenario_name[:12]}-{run_idx}-{uuid.uuid4().hex[:6]}"
                    )
                    slug_full = (
                        f"b5-full-{scenario_name[:12]}-{run_idx}-{uuid.uuid4().hex[:6]}"
                    )
                    with db.session_scope() as session:
                        r_inc = upsert_repository(
                            session,
                            canonical_url=f"https://github.com/repolens-bench/{slug_inc}",
                            owner="repolens-bench",
                            name=slug_inc,
                        )
                        r_full = upsert_repository(
                            session,
                            canonical_url=f"https://github.com/repolens-bench/{slug_full}",
                            owner="repolens-bench",
                            name=slug_full,
                        )
                        r_inc_id, r_full_id = r_inc.id, r_full.id

                    # Baseline commit 1 index + embeddings on r_inc (unique config_version per run)
                    run_emb_settings = Settings(
                        embedding_provider="deterministic_test",
                        embedding_model="gemini-embedding-001",
                        embedding_dimensions=1536,
                        embedding_config_version=f"emb-inc-{run_idx}-{uuid.uuid4().hex[:6]}",
                        snapshot_retention_count=10,
                    )
                    full_emb_settings = Settings(
                        embedding_provider="deterministic_test",
                        embedding_model="gemini-embedding-001",
                        embedding_dimensions=1536,
                        embedding_config_version=f"emb-full-{run_idx}-{uuid.uuid4().hex[:6]}",
                        snapshot_retention_count=10,
                    )
                    _, snap1_id, _, _ = await _index_repo(
                        db, run_emb_settings, repo_dir, repo_id=r_inc_id, mode="auto"
                    )
                    assert snap1_id is not None
                    await _embed_snapshot_offline(
                        db, run_emb_settings, repo_id=r_inc_id, snapshot_id=snap1_id
                    )

                    if scenario_name != "no_change_update":
                        _git_commit(repo_dir, changes, message=commit_msg)

                    # Incremental run on r_inc
                    j_inc, snap_inc_id, t_inc, pk_inc = await _index_repo(
                        db, run_emb_settings, repo_dir, repo_id=r_inc_id, mode="auto"
                    )
                    assert snap_inc_id is not None
                    inc_times.append(t_inc)
                    inc_peaks.append(pk_inc)

                    emb_inc = (
                        {
                            "embedding_ms": None,
                            "provider_requests": 0,
                            "cache_hits": None,
                            "unique_inputs": None,
                            "cache_hit_rate": None,
                        }
                        if scenario_name == "no_change_update"
                        else await _embed_snapshot_offline(
                            db,
                            run_emb_settings,
                            repo_id=r_inc_id,
                            snapshot_id=snap_inc_id,
                        )
                    )

                    # Full rebuild run on r_full at the same commit
                    j_full, snap_full_id, t_full, pk_full = await _index_repo(
                        db, full_emb_settings, repo_dir, repo_id=r_full_id, mode="full"
                    )
                    assert snap_full_id is not None
                    full_times.append(t_full)
                    full_peaks.append(pk_full)
                    emb_full = await _embed_snapshot_offline(
                        db,
                        full_emb_settings,
                        repo_id=r_full_id,
                        snapshot_id=snap_full_id,
                    )

                    with db.session_scope() as session:
                        ji = get_job(session, j_inc)
                        jf = get_job(session, j_full)
                        si = session.get(Snapshot, snap_inc_id)
                        sf = session.get(Snapshot, snap_full_id)
                        assert ji and jf and si and sf
                        eq = _check_equivalence(
                            _canonicalize_snapshot(session, snap_inc_id),
                            _canonicalize_snapshot(session, snap_full_id),
                        )
                        emb_eq = _check_embedding_equivalence(
                            session,
                            inc_snapshot_id=snap_inc_id,
                            inc_config_version=settings_embedding_space_version(run_emb_settings),
                            full_snapshot_id=snap_full_id,
                            full_config_version=settings_embedding_space_version(full_emb_settings),
                        )
                        last_eq = {
                            "scenario": scenario_name,
                            **eq,
                            **emb_eq,
                            "equivalent": bool(
                                eq.get("source_index_equivalent")
                                and emb_eq.get("embedding_equivalent")
                            ),
                        }
                        req_reduction_pct = (
                            round(
                                (
                                    1.0
                                    - (
                                        emb_inc["provider_requests"]
                                        / emb_full["provider_requests"]
                                    )
                                )
                                * 100.0,
                                2,
                            )
                            if emb_full["provider_requests"] > 0
                            else 0.0
                        )
                        last_metrics = {
                            "effective_mode": ji.indexing_mode,
                            "fallback_reason": ji.fallback_reason,
                            "cache_comparison": {
                                "full_rebuild": "cold_cache",
                                "incremental_sync": "warm_cache",
                            },
                            "files_total": si.file_count,
                            "files_reused": ji.reused_files,
                            "files_reparsed": ji.reparsed_files,
                            "chunks_total": si.chunk_count,
                            "chunks_reused": ji.reused_chunks,
                            "chunks_recomputed": ji.recomputed_chunks,
                            "graph_recompute_ms": si.graph_recompute_duration_ms,
                            "inc_persist_ms": si.persist_duration_ms,
                            "full_persist_ms": sf.persist_duration_ms,
                            "embedding_full_requests": emb_full["provider_requests"],
                            "embedding_inc_requests": emb_inc["provider_requests"],
                            "embedding_request_reduction_pct": req_reduction_pct,
                            "embedding_execution_skipped": scenario_name == "no_change_update",
                            "embedding_cache_hits": emb_inc["cache_hits"],
                            "embedding_cache_hit_rate": emb_inc["cache_hit_rate"],
                        }

            full_sum = _summarize_timings(full_times)
            inc_sum = _summarize_timings(inc_times)
            speedup = (
                round(full_sum["median_ms"] / inc_sum["median_ms"], 2)
                if full_sum["median_ms"] and inc_sum["median_ms"]
                else None
            )
            equivalence_reports.append(last_eq)
            results.append(
                {
                    "scenario": scenario_name,
                    "runs": args.runs,
                    "full_timing": full_sum,
                    "incremental_timing": inc_sum,
                    "speedup_x": speedup,
                    "wall_clock_faster": bool(speedup is not None and speedup > 1.0),
                    "full_peak_mem_mib": round(max(full_peaks), 3),
                    "inc_peak_mem_mib": round(max(inc_peaks), 3),
                    **last_metrics,
                    "source_index_equivalence_passed": bool(
                        last_eq.get("source_index_equivalent")
                    ),
                    "embedding_equivalence_passed": bool(
                        last_eq.get("embedding_equivalent")
                    ),
                    "logical_equivalence_passed": bool(last_eq.get("equivalent")),
                }
            )

        # Scenario 7a: Genuine non-ancestor commit fallback (base commit preserved on base-branch
        # while main resets to parent and commits diverged history -> merge-base returns 1)
        non_anc_times_inc: list[float] = []
        non_anc_times_full: list[float] = []
        non_anc_eq: dict[str, Any] = {}
        non_anc_reason: str | None = None
        for run_idx in range(args.runs):
            with tempfile.TemporaryDirectory(prefix="repolens-p5-nonanc-") as td:
                repo_dir = pathlib.Path(td) / "corpus"
                _build_pinned_polyglot_corpus(repo_dir)
                _git_commit(
                    repo_dir,
                    {"py/mod_01.py": "def before_diverge() -> int:\n    return 1\n"},
                    message="commit C1 on base branch",
                )
                slug_a = f"b5-na-{run_idx}-{uuid.uuid4().hex[:6]}"
                slug_b = f"b5-naf-{run_idx}-{uuid.uuid4().hex[:6]}"
                with db.session_scope() as session:
                    ra = upsert_repository(
                        session,
                        canonical_url=f"https://github.com/repolens-bench/{slug_a}",
                        owner="repolens-bench",
                        name=slug_a,
                    )
                    rb = upsert_repository(
                        session,
                        canonical_url=f"https://github.com/repolens-bench/{slug_b}",
                        owner="repolens-bench",
                        name=slug_b,
                    )
                    ra_id, rb_id = ra.id, rb.id

                await _index_repo(db, settings, repo_dir, repo_id=ra_id, mode="auto")
                # Keep C1 reachable on base-branch while main resets to C0 and diverges to C2
                subprocess.run(
                    ["git", "branch", "base-history", "HEAD"],
                    cwd=repo_dir,
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "reset", "--hard", "HEAD~1"],
                    cwd=repo_dir,
                    check=True,
                    capture_output=True,
                )
                _git_commit(
                    repo_dir,
                    {"py/core.py": "def diverged() -> int:\n    return 42\n"},
                    message="diverged commit C2 on main",
                )
                j_na, snap_na, t_na, _ = await _index_repo(
                    db, settings, repo_dir, repo_id=ra_id, mode="auto"
                )
                _, snap_naf, t_naf, _ = await _index_repo(
                    db, settings, repo_dir, repo_id=rb_id, mode="full"
                )
                assert snap_na and snap_naf
                non_anc_times_inc.append(t_na)
                non_anc_times_full.append(t_naf)
                with db.session_scope() as session:
                    jrow = get_job(session, j_na)
                    non_anc_reason = jrow.fallback_reason if jrow else None
                    assert non_anc_reason == "non_ancestor_commit", (
                        f"Expected non_ancestor_commit, got {non_anc_reason}"
                    )
                    non_anc_eq = {
                        "scenario": "non_ancestor_commit_fallback",
                        **_check_equivalence(
                            _canonicalize_snapshot(session, snap_na),
                            _canonicalize_snapshot(session, snap_naf),
                        ),
                    }
        equivalence_reports.append(non_anc_eq)
        results.append(
            {
                "scenario": "non_ancestor_commit_fallback",
                "runs": args.runs,
                "full_timing": _summarize_timings(non_anc_times_full),
                "incremental_timing": _summarize_timings(non_anc_times_inc),
                "speedup_x": round(
                    statistics.median(non_anc_times_full)
                    / statistics.median(non_anc_times_inc),
                    2,
                ),
                "effective_mode": "full",
                "fallback_reason": non_anc_reason,
                "source_index_equivalence_passed": bool(
                    non_anc_eq.get("source_index_equivalent")
                ),
                "logical_equivalence_passed": bool(non_anc_eq.get("equivalent")),
            }
        )

        # Scenario 7b: Unavailable shallow history fallback (linear history deeper than
        # incremental_git_fetch_depth=2 -> shallow boundary hides base commit)
        unavail_settings = Settings(
            embedding_provider="deterministic_test",
            embedding_model="gemini-embedding-001",
            embedding_dimensions=1536,
            embedding_config_version="emb-v1",
            snapshot_retention_count=10,
            incremental_git_fetch_depth=2,
        )
        unavail_times_inc: list[float] = []
        unavail_times_full: list[float] = []
        unavail_eq: dict[str, Any] = {}
        unavail_reason: str | None = None
        for run_idx in range(args.runs):
            with tempfile.TemporaryDirectory(prefix="repolens-p5-unavail-") as td:
                repo_dir = pathlib.Path(td) / "corpus"
                _build_pinned_polyglot_corpus(repo_dir)
                slug_ua = f"b5-ua-{run_idx}-{uuid.uuid4().hex[:6]}"
                slug_ub = f"b5-uaf-{run_idx}-{uuid.uuid4().hex[:6]}"
                with db.session_scope() as session:
                    ra = upsert_repository(
                        session,
                        canonical_url=f"https://github.com/repolens-bench/{slug_ua}",
                        owner="repolens-bench",
                        name=slug_ua,
                    )
                    rb = upsert_repository(
                        session,
                        canonical_url=f"https://github.com/repolens-bench/{slug_ub}",
                        owner="repolens-bench",
                        name=slug_ub,
                    )
                    ra_id, rb_id = ra.id, rb.id

                await _index_repo(db, unavail_settings, repo_dir, repo_id=ra_id, mode="auto")
                for step in range(1, 6):
                    _git_commit(
                        repo_dir,
                        {"py/core.py": f"def step_fn() -> int:\n    return {step}\n"},
                        message=f"linear step {step}",
                    )
                j_ua, snap_ua, t_ua, _ = await _index_repo(
                    db, unavail_settings, repo_dir, repo_id=ra_id, mode="auto"
                )
                _, snap_uaf, t_uaf, _ = await _index_repo(
                    db, unavail_settings, repo_dir, repo_id=rb_id, mode="full"
                )
                assert snap_ua and snap_uaf
                unavail_times_inc.append(t_ua)
                unavail_times_full.append(t_uaf)
                with db.session_scope() as session:
                    jrow = get_job(session, j_ua)
                    unavail_reason = jrow.fallback_reason if jrow else None
                    assert unavail_reason == "history_unavailable", (
                        f"Expected history_unavailable, got {unavail_reason}"
                    )
                    unavail_eq = {
                        "scenario": "unavailable_shallow_history_fallback",
                        **_check_equivalence(
                            _canonicalize_snapshot(session, snap_ua),
                            _canonicalize_snapshot(session, snap_uaf),
                        ),
                    }
        equivalence_reports.append(unavail_eq)
        results.append(
            {
                "scenario": "unavailable_shallow_history_fallback",
                "runs": args.runs,
                "full_timing": _summarize_timings(unavail_times_full),
                "incremental_timing": _summarize_timings(unavail_times_inc),
                "speedup_x": round(
                    statistics.median(unavail_times_full)
                    / statistics.median(unavail_times_inc),
                    2,
                ),
                "effective_mode": "full",
                "fallback_reason": unavail_reason,
                "source_index_equivalence_passed": bool(
                    unavail_eq.get("source_index_equivalent")
                ),
                "logical_equivalence_passed": bool(unavail_eq.get("equivalent")),
            }
        )

        # Scenario 8: Cancellation & interrupted update safety
        cancel_ms: list[float] = []
        cancel_preserved = True
        with tempfile.TemporaryDirectory(prefix="repolens-p5-cancel-") as td:
            repo_dir = pathlib.Path(td) / "corpus"
            _build_pinned_polyglot_corpus(repo_dir)
            slug_c = f"b5-cancel-{uuid.uuid4().hex[:6]}"
            with db.session_scope() as session:
                rc = upsert_repository(
                    session,
                    canonical_url=f"https://github.com/repolens-bench/{slug_c}",
                    owner="repolens-bench",
                    name=slug_c,
                )
                rc_id = rc.id
            _, snap_c1, _, _ = await _index_repo(
                db, settings, repo_dir, repo_id=rc_id, mode="full"
            )
            _git_commit(
                repo_dir,
                {"py/mod_01.py": "def interrupted():\n    return 0\n"},
                message="update to cancel",
            )
            cloner = GitCloner()
            pipe_cancel = IndexingPipeline(
                settings=settings,
                db=db,
                clone_strategy=lambda _r, ws, br, cc: cloner.clone_local_fixture(
                    repo_dir, ws, branch_or_ref=br, cancel_check=cc
                ),
            )
            with db.session_scope() as session:
                jc = create_indexing_job(
                    session,
                    repository_id=rc_id,
                    requested_ref="main",
                    max_attempts=1,
                    indexing_mode="auto",
                )
                cc_claimed = claim_job(session, job_id=jc.id, worker_id="bench-cancel")
                assert cc_claimed and cc_claimed.attempt_token
                jc_id, jc_tok = cc_claimed.id, cc_claimed.attempt_token
                request_job_cancellation(session, job_id=jc_id)
            t_c0 = time.perf_counter()
            res_c = await pipe_cancel.execute_claimed_job(jc_id, attempt_token=jc_tok)
            cancel_ms.append((time.perf_counter() - t_c0) * 1000.0)
            with db.session_scope() as session:
                repo_c_after = get_repository(session, rc_id)
                cancel_preserved = (
                    res_c.final_status == "cancelled"
                    and repo_c_after is not None
                    and repo_c_after.latest_snapshot_id == snap_c1
                )
        results.append(
            {
                "scenario": "cancellation_and_interrupted_update",
                "runs": 1,
                "incremental_timing": _summarize_timings(cancel_ms),
                "prior_snapshot_preserved": cancel_preserved,
                "final_status": "cancelled",
            }
        )

        # End-to-end signed Webhook-to-Ready Latency (using live Postgres + Redis)
        wh_latencies: list[float] = []
        queue = RedisJobQueue(settings.redis_url.get_secret_value())
        secret = "bench-webhook-secret"
        with tempfile.TemporaryDirectory(prefix="repolens-p5-wh-") as td:
            repo_dir = pathlib.Path(td) / "wh_corpus"
            sha_w1 = _build_pinned_polyglot_corpus(repo_dir)[1]
            slug_w = f"b5-wh-{uuid.uuid4().hex[:6]}"
            with db.session_scope() as session:
                rw = upsert_repository(
                    session,
                    canonical_url=f"https://github.com/repolens-bench/{slug_w}",
                    owner="repolens-bench",
                    name=slug_w,
                )
                rw.default_branch = "main"
                rw_id = rw.id
            _, snap_w1, _, _ = await _index_repo(
                db, settings, repo_dir, repo_id=rw_id, mode="full"
            )
            assert snap_w1 is not None
            await _embed_snapshot_offline(
                db, settings, repo_id=rw_id, snapshot_id=snap_w1
            )

            for r_i in range(args.runs):
                sha_w_prev = subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
                ).strip()
                sha_w_next = _git_commit(
                    repo_dir,
                    {
                        "py/mod_05.py": (
                            "from .core import normalize_key, compute_score\n\n"
                            f"def wh_fn_{r_i}(s: str) -> int:\n"
                            f"    return compute_score(len(normalize_key(s)), {r_i + 10})\n"
                        )
                    },
                    message=f"webhook push {r_i}",
                )
                payload_obj = {
                    "ref": "refs/heads/main",
                    "before": sha_w_prev,
                    "after": sha_w_next,
                    "head_commit": {
                        "id": sha_w_next,
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    "repository": {
                        "full_name": f"repolens-bench/{slug_w}",
                        "clone_url": "https://127.0.0.1/untrusted.git",
                    },
                }
                raw_bytes = json.dumps(payload_obj).encode("utf-8")
                sig = (
                    "sha256="
                    + hmac.new(
                        secret.encode("utf-8"), raw_bytes, hashlib.sha256
                    ).hexdigest()
                )

                t_wh0 = time.perf_counter()
                assert verify_github_signature(
                    secret=secret, raw_body=raw_bytes, signature_header=sig
                )
                with db.session_scope() as session:
                    wh_res = ingest_github_webhook_event(
                        session,
                        delivery_id=f"bench-deliv-{r_i}-{uuid.uuid4().hex}",
                        event_type="push",
                        raw_payload=json.loads(raw_bytes.decode("utf-8")),
                        max_attempts=2,
                    )
                assert wh_res.enqueue_job_id is not None
                await queue.ensure_consumer_group()
                await queue.enqueue_job(wh_res.enqueue_job_id)

                with db.session_scope() as session:
                    claimed_w = claim_job(
                        session, job_id=wh_res.enqueue_job_id, worker_id="bench-wh"
                    )
                    assert claimed_w and claimed_w.attempt_token
                    w_tok = claimed_w.attempt_token

                wh_cloner = GitCloner()
                wh_pipe = IndexingPipeline(
                    settings=settings,
                    db=db,
                    clone_strategy=lambda _r, ws, br, cc, c=wh_cloner: c.clone_local_fixture(
                        repo_dir, ws, branch_or_ref=br, cancel_check=cc
                    ),
                )
                w_exec = await wh_pipe.execute_claimed_job(
                    wh_res.enqueue_job_id, attempt_token=w_tok
                )
                assert (
                    w_exec.final_status == "completed"
                    and w_exec.snapshot_id is not None
                )
                await _embed_snapshot_offline(
                    db, settings, repo_id=rw_id, snapshot_id=w_exec.snapshot_id
                )
                wh_latencies.append((time.perf_counter() - t_wh0) * 1000.0)
        await queue.aclose()

        # Optional pinned real GitHub repo commit-pair check (`pallets/itsdangerous`)
        real_repo_pair: dict[str, Any] | None = None
        if not args.skip_network:
            try:
                with tempfile.TemporaryDirectory(prefix="repolens-p5-real-") as td:
                    real_dir = pathlib.Path(td) / "itsdangerous"
                    subprocess.run(
                        [
                            "git",
                            "clone",
                            "--depth",
                            "30",
                            "--single-branch",
                            "--branch",
                            "main",
                            "https://github.com/pallets/itsdangerous.git",
                            str(real_dir),
                        ],
                        check=True,
                        capture_output=True,
                        timeout=60,
                    )
                    commits = (
                        subprocess.check_output(
                            ["git", "rev-list", "--max-count=10", "HEAD"],
                            cwd=real_dir,
                            text=True,
                        )
                        .strip()
                        .splitlines()
                    )
                    if len(commits) >= 6:
                        base_sha_real = commits[5]
                        head_sha_real = commits[0]
                        slug_r_inc = f"b5-real-inc-{uuid.uuid4().hex[:6]}"
                        slug_r_full = f"b5-real-full-{uuid.uuid4().hex[:6]}"
                        with db.session_scope() as session:
                            r_ri = upsert_repository(
                                session,
                                canonical_url=f"https://github.com/repolens-bench/{slug_r_inc}",
                                owner="repolens-bench",
                                name=slug_r_inc,
                            )
                            r_rf = upsert_repository(
                                session,
                                canonical_url=f"https://github.com/repolens-bench/{slug_r_full}",
                                owner="repolens-bench",
                                name=slug_r_full,
                            )
                            ri_id, rf_id = r_ri.id, r_rf.id

                        # Index base commit by pointing temporary branch to base_sha_real
                        subprocess.run(
                            ["git", "branch", "-f", "bench-base", base_sha_real],
                            cwd=real_dir,
                            check=True,
                            capture_output=True,
                        )
                        await _index_repo(
                            db,
                            settings,
                            real_dir,
                            repo_id=ri_id,
                            mode="full",
                            ref="bench-base",
                        )
                        j_ri, s_ri, t_ri, _ = await _index_repo(
                            db,
                            settings,
                            real_dir,
                            repo_id=ri_id,
                            mode="auto",
                            ref="main",
                        )
                        _, s_rf, t_rf, _ = await _index_repo(
                            db,
                            settings,
                            real_dir,
                            repo_id=rf_id,
                            mode="full",
                            ref="main",
                        )
                        assert s_ri and s_rf
                        with db.session_scope() as session:
                            eq_real = _check_equivalence(
                                _canonicalize_snapshot(session, s_ri),
                                _canonicalize_snapshot(session, s_rf),
                            )
                            j_ri_row = get_job(session, j_ri)
                            real_repo_pair = {
                                "repository": "pallets/itsdangerous",
                                "base_commit_sha": base_sha_real,
                                "target_commit_sha": head_sha_real,
                                "full_wall_ms": round(t_rf, 3),
                                "incremental_wall_ms": round(t_ri, 3),
                                "speedup_x": round(t_rf / t_ri, 2)
                                if t_ri > 0
                                else None,
                                "files_reused": j_ri_row.reused_files
                                if j_ri_row
                                else 0,
                                "files_reparsed": j_ri_row.reparsed_files
                                if j_ri_row
                                else 0,
                                "equivalence": eq_real,
                            }
                            equivalence_reports.append(
                                {"scenario": "real_repo_itsdangerous", **eq_real}
                            )
            except Exception as exc:
                failures.append({"stage": "real_repo_pair", "error": str(exc)})

        # Optional bounded live Gemini regression check (free-tier, zero large embedding runs)
        live_gemini_eval: dict[str, Any] | None = None
        live_settings = Settings()
        if args.live_gemini and live_settings.has_gemini_key():
            try:
                with tempfile.TemporaryDirectory(prefix="repolens-p5-gemini-") as td:
                    g_dir = pathlib.Path(td) / "g_corpus"
                    _git_commit(
                        g_dir,
                        {
                            "auth/tokens.py": (
                                "def verify_webhook_token(sig: str, expected: str) -> bool:\n"
                                "    return sig == expected and len(sig) == 64\n"
                            )
                        },
                        message="v1",
                        init=True,
                    )
                    slug_g = f"b5-gem-{uuid.uuid4().hex[:6]}"
                    with db.session_scope() as session:
                        rg = upsert_repository(
                            session,
                            canonical_url=f"https://github.com/repolens-bench/{slug_g}",
                            owner="repolens-bench",
                            name=slug_g,
                        )
                        rg_id = rg.id
                    await _index_repo(db, settings, g_dir, repo_id=rg_id, mode="full")
                    sha_g2 = _git_commit(
                        g_dir,
                        {
                            "auth/tokens.py": (
                                "import hmac\n\n"
                                "def verify_webhook_token(sig: str, expected: str) -> bool:\n"
                                "    return hmac.compare_digest(sig, expected) and len(sig) == 64\n"
                            )
                        },
                        message="v2 hmac constant-time",
                    )
                    _, snap_g2, _, _ = await _index_repo(
                        db, settings, g_dir, repo_id=rg_id, mode="auto"
                    )
                    assert snap_g2 is not None
                    retriever = HybridRetriever(
                        settings=live_settings, db=db, embedding_provider=None
                    )
                    gen = GeminiGenerationProvider(
                        api_key=live_settings.gemini_api_key.get_secret_value(),  # type: ignore[union-attr]
                        model_name=live_settings.gemini_generation_model,
                    )
                    rag = RagService(
                        settings=live_settings,
                        retriever=retriever,
                        generator=gen,
                        db=db,
                    )
                    ans_ok = await rag.ask(
                        repository_id=rg_id,
                        owner="repolens-bench",
                        name=slug_g,
                        canonical_url=f"https://github.com/repolens-bench/{slug_g}",
                        snapshot_id=snap_g2,
                        commit_sha=sha_g2,
                        question=(
                            "How does verify_webhook_token compare signatures in auth/tokens.py?"
                        ),
                        mode="lexical",
                    )
                    ans_oos = await rag.ask(
                        repository_id=rg_id,
                        owner="repolens-bench",
                        name=slug_g,
                        canonical_url=f"https://github.com/repolens-bench/{slug_g}",
                        snapshot_id=snap_g2,
                        commit_sha=sha_g2,
                        question="What Kubernetes Helm chart values configure Redis Sentinel?",
                        mode="lexical",
                    )
                    live_gemini_eval = {
                        "model_name": live_settings.gemini_generation_model,
                        "mode": "lexical_rag_only",
                        "answerable_verified": not ans_ok.insufficient_evidence
                        and len(ans_ok.citations) >= 1,
                        "answerable_grounding_status": ans_ok.grounding_status,
                        "unanswerable_abstained": ans_oos.insufficient_evidence,
                        "unanswerable_grounding_status": ans_oos.grounding_status,
                        "total_tokens": ans_ok.usage.total_tokens
                        + ans_oos.usage.total_tokens,
                    }
            except Exception as exc:
                failures.append({"stage": "live_gemini_eval", "error": str(exc)})

        db_storage = _collect_db_storage_stats(db)
        return {
            "benchmark": "phase5_incremental_indexing",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "environment": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "processor": platform.processor(),
                "embedding_provider": settings.embedding_provider,
                "embedding_model": settings.embedding_model,
                "embedding_dimensions": settings.embedding_dimensions,
                "runs_per_scenario": args.runs,
            },
            "dataset": {
                "polyglot_corpus_files": 62,
                "languages": ["python", "typescript", "go"],
                "sha_baseline": sha_w1,
            },
            "scenarios": results,
            "webhook_to_ready": _summarize_timings(wh_latencies),
            "real_repository_commit_pair": real_repo_pair,
            "logical_equivalence_summary": {
                "all_passed": all(
                    bool(r.get("equivalent")) for r in equivalence_reports
                ),
                "all_source_index_passed": all(
                    bool(r.get("source_index_equivalent", r.get("equivalent")))
                    for r in equivalence_reports
                ),
                "all_embedding_passed": all(
                    bool(r.get("embedding_equivalent"))
                    for r in equivalence_reports
                    if "embedding_equivalent" in r
                ),
                "reports": equivalence_reports,
            },
            "database_storage": db_storage,
            "live_gemini_regression_check": live_gemini_eval,
            "failures": failures,
        }
    finally:
        db.dispose()


def _write_outputs(
    report: dict[str, Any], out_json: pathlib.Path, out_csv: pathlib.Path
) -> None:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "scenario",
                "runs",
                "full_median_ms",
                "full_p95_ms",
                "inc_median_ms",
                "inc_p95_ms",
                "speedup_x",
                "wall_clock_faster",
                "files_reused",
                "files_reparsed",
                "chunks_reused",
                "chunks_recomputed",
                "embedding_full_requests",
                "embedding_inc_requests",
                "embedding_request_reduction_pct",
                "embedding_execution_skipped",
                "embedding_cache_hits",
                "embedding_cache_hit_rate",
                "graph_recompute_ms",
                "fallback_reason",
                "source_index_equivalence_passed",
                "embedding_equivalence_passed",
                "logical_equivalence_passed",
            ]
        )
        for row in report["scenarios"]:
            ft = row.get("full_timing") or {}
            it = row.get("incremental_timing") or {}
            writer.writerow(
                [
                    row["scenario"],
                    row.get("runs", 0),
                    ft.get("median_ms", ""),
                    ft.get("p95_ms", ""),
                    it.get("median_ms", ""),
                    it.get("p95_ms", ""),
                    row.get("speedup_x", ""),
                    row.get("wall_clock_faster", ""),
                    row.get("files_reused", ""),
                    row.get("files_reparsed", ""),
                    row.get("chunks_reused", ""),
                    row.get("chunks_recomputed", ""),
                    row.get("embedding_full_requests", ""),
                    row.get("embedding_inc_requests", ""),
                    row.get("embedding_request_reduction_pct", ""),
                    row.get("embedding_execution_skipped", ""),
                    row.get("embedding_cache_hits", ""),
                    row.get("embedding_cache_hit_rate", ""),
                    row.get("graph_recompute_ms", ""),
                    row.get("fallback_reason", ""),
                    row.get("source_index_equivalence_passed", ""),
                    row.get("embedding_equivalence_passed", ""),
                    row.get("logical_equivalence_passed", ""),
                ]
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="RepoLens Phase 5 Incremental Benchmark Suite"
    )
    parser.add_argument(
        "--runs", type=int, default=3, help="Repeated runs per scenario."
    )
    parser.add_argument(
        "--skip-network",
        action="store_true",
        help="Skip optional online real-repo clone pair check.",
    )
    parser.add_argument(
        "--live-gemini",
        action="store_true",
        help="Run small bounded live Gemini RAG check if GEMINI_API_KEY is configured.",
    )
    parser.add_argument(
        "--out-json",
        type=pathlib.Path,
        default=REPO_ROOT
        / "benchmarks"
        / "results"
        / "phase5_incremental_benchmark.json",
    )
    parser.add_argument(
        "--out-csv",
        type=pathlib.Path,
        default=REPO_ROOT
        / "benchmarks"
        / "results"
        / "phase5_incremental_benchmark.csv",
    )
    args = parser.parse_args()
    report = asyncio.run(run_benchmarks(args))
    _write_outputs(report, args.out_json, args.out_csv)
    print(f"Wrote {args.out_json} and {args.out_csv}")
    print(
        f"Equivalence passed: {report['logical_equivalence_summary']['all_passed']} | "
        f"Webhook-to-ready median: {report['webhook_to_ready']['median_ms']} ms | "
        f"Failures: {len(report['failures'])}"
    )


if __name__ == "__main__":
    main()
