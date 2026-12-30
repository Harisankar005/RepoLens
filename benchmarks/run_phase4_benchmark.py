"""Reproducible Phase 4 benchmark harness for RepoLens Dependency Graph & Code Intelligence.

Measures:
1. Synthetic ground-truth dependency extraction precision & recall (Python, JS/TS, Go).
2. Cycle detection correctness (Tarjan SCC) & impact-analysis accuracy on controlled fixtures.
3. Real-repository graph construction time, node/edge counts, resolution/unresolved rates, and
   PostgreSQL storage overhead across pinned commits (`pallets/itsdangerous`, `pallets/click`,
   `gin-gonic/gin`, `colinhacks/zod`).
4. Bounded traversal median & p95 latency across graph sizes and depths (1, 2, 3).
5. Graph-assisted vs ordinary RAG retrieval comparison on dependency-focused questions
   using `deterministic_test` (zero paid API charges).

Usage:
    python benchmarks/run_phase4_benchmark.py \
        --output-json benchmarks/results/phase4_graph_benchmark.json \
        --output-csv benchmarks/results/phase4_graph_benchmark.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import pathlib
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
for p in (str(REPO_ROOT), str(BACKEND_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sqlalchemy import select, text

from repolens_api.ai.embeddings import DeterministicTestEmbeddingProvider
from repolens_api.core.config import Settings
from repolens_api.db import repository_store
from repolens_api.db.models import GraphNode
from repolens_api.db.session import Database
from repolens_api.graph import ParsedFileInput, build_snapshot_dependency_graph, parse_go_module_path
from repolens_api.graph.analysis import (
    analyze_impact,
    detect_cycles,
    explore_neighborhood,
    find_shortest_dependency_path,
)
from repolens_api.indexing import ChunkConfig, chunk_parsed_file, detect_language, parse_source_bytes
from repolens_api.ingestion.file_filter import discover_eligible_files
from repolens_api.rag.generator import DeterministicTestGenerationProvider
from repolens_api.rag.service import RagService
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker.embedding_pipeline import EmbeddingPipeline

REAL_REPOS: list[dict[str, str]] = [
    {
        "name": "pallets/itsdangerous",
        "repo_url": "https://github.com/pallets/itsdangerous",
        "commit_sha": "672971d66a2ef9f85151e53283113f33d642dabd",
        "language": "python",
    },
    {
        "name": "pallets/click",
        "repo_url": "https://github.com/pallets/click",
        "commit_sha": "fb0a8e1a6283e5267478120a6cc0a01909fff3b0",
        "language": "python",
    },
    {
        "name": "gin-gonic/gin",
        "repo_url": "https://github.com/gin-gonic/gin",
        "commit_sha": "83c3daf63456e7c05774e27678c345cad2f11a8d",
        "language": "go",
    },
    {
        "name": "colinhacks/zod",
        "repo_url": "https://github.com/colinhacks/zod",
        "commit_sha": "43ef1883df72bf73116cd49c5f9e5be057a6ced1",
        "language": "typescript",
    },
]


@dataclass(frozen=True)
class IndexedGraphRepo:
    name: str
    owner: str
    repo_name: str
    canonical_url: str
    commit_sha: str
    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    file_count: int
    chunk_count: int
    symbol_count: int
    node_count: int
    edge_count: int
    extract_ms: float
    persist_ms: float
    resolved_internal: int
    resolved_external: int
    ambiguous: int
    unresolved: int
    duplicate_collapsed: int


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (p / 100.0)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)


def summarize_ms(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean_ms": 0.0, "median_ms": 0.0, "p95_ms": 0.0}
    return {
        "mean_ms": round(statistics.mean(values), 3),
        "median_ms": round(statistics.median(values), 3),
        "p95_ms": round(percentile(values, 95.0), 3),
    }


def _ensure_checkout(
    spec: dict[str, str],
    repos_dir: pathlib.Path | None,
    temp_root: pathlib.Path,
) -> pathlib.Path:
    owner, repo_name = spec["name"].split("/", 1)
    commit_sha = spec["commit_sha"]
    if repos_dir is not None:
        for cand in (repos_dir / repo_name, repos_dir / f"{owner}__{repo_name}"):
            if cand.exists():
                head = subprocess.run(
                    ["git", "-C", str(cand), "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                if head == commit_sha:
                    return cand

    dest = temp_root / repo_name
    if dest.exists():
        shutil.rmtree(dest)
    subprocess.run(
        ["git", "clone", "--quiet", "--filter=blob:none", spec["repo_url"], str(dest)],
        check=True,
    )
    subprocess.run(["git", "-C", str(dest), "checkout", "--quiet", commit_sha], check=True)
    return dest


def _index_repo_with_graph(
    db: Database,
    settings: Settings,
    *,
    spec: dict[str, str],
    checkout_dir: pathlib.Path,
) -> IndexedGraphRepo:
    owner, repo_name = spec["name"].split("/", 1)
    canonical_url = f"https://github.com/{owner}/{repo_name}"
    commit_sha = spec["commit_sha"]

    discovery = discover_eligible_files(
        checkout_dir,
        max_file_count=settings.max_file_count,
        max_file_size_bytes=settings.max_file_size_bytes,
        max_total_indexed_bytes=settings.max_total_indexed_bytes,
    )
    chunk_cfg = ChunkConfig(
        max_chars=settings.chunk_max_chars,
        min_chars=settings.chunk_min_chars,
        overlap_chars=settings.chunk_overlap_chars,
    )
    go_mod_path = checkout_dir / "go.mod"
    go_module_path = (
        parse_go_module_path(go_mod_path.read_bytes()) if go_mod_path.is_file() else None
    )

    files_in: list[repository_store.FilePersistInput] = []
    chunks_in: list[repository_store.ChunkPersistInput] = []
    symbols_in: list[repository_store.SymbolPersistInput] = []
    parsed_inputs: list[ParsedFileInput] = []
    failed_count = 0

    for item in discovery.eligible_files:
        rel_path = item.relative_path
        raw = item.raw_bytes
        lang = detect_language(rel_path)
        parsed = parse_source_bytes(raw, language=lang)
        if parsed.parse_status == "failed":
            failed_count += 1
        parsed_inputs.append(
            ParsedFileInput(
                file_path=rel_path,
                language=lang,
                source_bytes=raw,
                parsed=parsed,
            )
        )
        files_in.append(
            repository_store.FilePersistInput(
                path=rel_path,
                language=lang,
                size_bytes=item.size_bytes,
                content_sha256=item.content_sha256,
                line_count=item.line_count,
                parse_status=parsed.parse_status,
                parse_error=parsed.parse_error,
            )
        )
        for idx, ch in enumerate(
            chunk_parsed_file(
                file_path=rel_path,
                source_bytes=raw,
                parsed=parsed,
                commit_sha=commit_sha,
                config=chunk_cfg,
            )
        ):
            chunks_in.append(
                repository_store.ChunkPersistInput(
                    file_path=rel_path,
                    chunk_uid=ch.chunk_uid,
                    chunk_index=idx,
                    source_text=ch.source_text,
                    chunk_type=ch.chunk_type,
                    qualified_name=ch.qualified_name,
                    start_line=ch.start_line,
                    end_line=ch.end_line,
                    start_byte=ch.start_byte,
                    end_byte=ch.end_byte,
                    content_sha256=ch.content_sha256,
                    char_count=ch.char_count,
                    metadata_json=ch.metadata,
                )
            )
        for sym in parsed.symbols:
            symbols_in.append(
                repository_store.SymbolPersistInput(
                    file_path=rel_path,
                    name=sym.name,
                    qualified_name=sym.qualified_name,
                    symbol_type=sym.symbol_type,
                    scope=sym.scope,
                    signature=sym.signature,
                    docstring=sym.docstring,
                    start_line=sym.start_line,
                    end_line=sym.end_line,
                    start_byte=sym.start_byte,
                    end_byte=sym.end_byte,
                    metadata_json=dict(sym.metadata),
                )
            )

    t_ext = time.perf_counter()
    graph_res = build_snapshot_dependency_graph(
        parsed_files=parsed_inputs,
        go_module_path=go_module_path,
    )
    extract_ms = (time.perf_counter() - t_ext) * 1000.0

    with db.session_scope() as session:
        repo = repository_store.upsert_repository(
            session, canonical_url=canonical_url, owner=owner, name=repo_name
        )
        t_per = time.perf_counter()
        snap = repository_store.publish_snapshot_atomically(
            session,
            repository_id=repo.id,
            commit_sha=commit_sha,
            branch_or_ref=commit_sha,
            parser_config_version=chunk_cfg.parser_config_version,
            chunk_config=chunk_cfg.to_dict(),
            started_at=datetime.now(UTC),
            clone_duration_ms=0.0,
            parse_duration_ms=0.0,
            persist_started_at=t_per,
            skipped_file_count=discovery.skipped_count,
            failed_file_count=failed_count,
            files=files_in,
            chunks=chunks_in,
            symbols=symbols_in,
            graph_nodes=graph_res.nodes,
            graph_edges=graph_res.edges,
        )
        session.commit()
        persist_ms = (time.perf_counter() - t_per) * 1000.0
        return IndexedGraphRepo(
            name=spec["name"],
            owner=owner,
            repo_name=repo_name,
            canonical_url=canonical_url,
            commit_sha=commit_sha,
            repository_id=repo.id,
            snapshot_id=snap.id,
            file_count=len(files_in),
            chunk_count=len(chunks_in),
            symbol_count=len(symbols_in),
            node_count=len(graph_res.nodes),
            edge_count=len(graph_res.edges),
            extract_ms=round(extract_ms, 2),
            persist_ms=round(persist_ms, 2),
            resolved_internal=graph_res.resolved_internal_count,
            resolved_external=graph_res.resolved_external_count,
            ambiguous=graph_res.ambiguous_count,
            unresolved=graph_res.unresolved_count,
            duplicate_collapsed=graph_res.duplicate_edges_collapsed,
        )


def _evaluate_synthetic_ground_truth(db: Database, settings: Settings) -> dict[str, Any]:
    """Evaluate extraction precision/recall, SCC cycles, and impact accuracy on annotated fixtures."""
    go_mod = b"module github.com/bench/poly\n\ngo 1.22\n"
    synthetic_files: dict[str, tuple[str, str]] = {
        # Python: imports, inheritance, Protocol implementation, calls, external, cycle
        "py/__init__.py": ("python", ""),
        "py/base.py": (
            "python",
            "from typing import Protocol\n\n"
            "class Storage(Protocol):\n"
            "    def write(self, data: str) -> None:\n        pass\n\n"
            "class BaseWorker:\n"
            "    def boot(self) -> None:\n        pass\n",
        ),
        "py/worker.py": (
            "python",
            "import json\n"
            "from .base import BaseWorker, Storage\n\n"
            "class FileWorker(BaseWorker, Storage):\n"
            "    def write(self, data: str) -> None:\n"
            "        self.boot()\n"
            "        json.dumps({'v': data})\n",
        ),
        "py/cycle_x.py": (
            "python",
            "from . import cycle_y\n\ndef fx() -> int:\n    return cycle_y.fy()\n",
        ),
        "py/cycle_y.py": (
            "python",
            "from . import cycle_x\n\ndef fy() -> int:\n    return cycle_x.fx()\n",
        ),
        # TypeScript: imports, extends, implements, calls, external
        "ts/contracts.ts": (
            "typescript",
            "export interface Logger {\n  log(msg: string): void;\n}\n"
            "export class BaseClient {\n  ping(): void {}\n}\n",
        ),
        "ts/client.ts": (
            "typescript",
            "import lodash from 'lodash';\n"
            "import { BaseClient, Logger } from './contracts';\n\n"
            "export class ApiClient extends BaseClient implements Logger {\n"
            "  log(msg: string): void {\n"
            "    this.ping();\n"
            "    lodash.trim(msg);\n"
            "  }\n"
            "}\n",
        ),
        # Go: module import, stdlib import, embedding, interface assertion, method & package call
        "go/core/core.go": (
            "go",
            'package core\n\ntype Runner interface {\n\tRun()\n}\n\n'
            "type BaseRunner struct{}\n\nfunc InitCore() {}\n",
        ),
        "go/app/main.go": (
            "go",
            'package app\n\nimport (\n\t"fmt"\n\t"github.com/bench/poly/go/core"\n)\n\n'
            "type App struct {\n\t*core.BaseRunner\n}\n\n"
            "var _ core.Runner = (*App)(nil)\n\n"
            "func (a *App) Start() {\n\ta.Stop()\n\tcore.InitCore()\n\tfmt.Println(\"ok\")\n}\n\n"
            "func (a *App) Stop() {}\n",
        ),
    }

    # Annotated ground-truth set of (edge_type, source_key_prefix, target_key_or_id, target_kind)
    expected_edges: set[tuple[str, str, str, str]] = {
        ("imports", "file:py/worker.py", "external:python:json", "external"),
        ("imports", "file:py/worker.py", "file:py/base.py", "internal"),
        ("inherits", "symbol:py/worker.py#FileWorker", "symbol:py/base.py#BaseWorker", "internal"),
        ("implements", "symbol:py/worker.py#FileWorker", "symbol:py/base.py#Storage", "internal"),
        ("calls", "symbol:py/worker.py#FileWorker.write", "external:python:json.dumps", "external"),
        ("imports", "file:py/cycle_x.py", "file:py/cycle_y.py", "internal"),
        ("imports", "file:py/cycle_y.py", "file:py/cycle_x.py", "internal"),
        ("calls", "symbol:py/cycle_x.py#fx", "symbol:py/cycle_y.py#fy", "internal"),
        ("calls", "symbol:py/cycle_y.py#fy", "symbol:py/cycle_x.py#fx", "internal"),
        ("imports", "file:ts/client.ts", "external:typescript:lodash", "external"),
        ("imports", "file:ts/client.ts", "file:ts/contracts.ts", "internal"),
        ("inherits", "symbol:ts/client.ts#ApiClient", "symbol:ts/contracts.ts#BaseClient", "internal"),
        ("implements", "symbol:ts/client.ts#ApiClient", "symbol:ts/contracts.ts#Logger", "internal"),
        ("calls", "symbol:ts/client.ts#ApiClient.log", "external:typescript:lodash.trim", "external"),
        ("imports", "file:go/app/main.go", "external:go:fmt", "external"),
        ("imports", "file:go/app/main.go", "file:go/core/core.go", "internal"),
        ("inherits", "symbol:go/app/main.go#App", "symbol:go/core/core.go#BaseRunner", "internal"),
        ("implements", "symbol:go/app/main.go#App", "symbol:go/core/core.go#Runner", "internal"),
        ("calls", "symbol:go/app/main.go#App.Start", "symbol:go/app/main.go#App.Stop", "internal"),
        ("calls", "symbol:go/app/main.go#App.Start", "symbol:go/core/core.go#InitCore", "internal"),
        ("calls", "symbol:go/app/main.go#App.Start", "external:go:fmt.Println", "external"),
    }

    parsed_inputs: list[ParsedFileInput] = []
    files_in: list[repository_store.FilePersistInput] = []
    chunks_in: list[repository_store.ChunkPersistInput] = []
    symbols_in: list[repository_store.SymbolPersistInput] = []
    chunk_cfg = ChunkConfig()

    for path, (lang, src) in synthetic_files.items():
        raw = src.encode("utf-8")
        parsed = parse_source_bytes(raw, language=lang)
        parsed_inputs.append(
            ParsedFileInput(file_path=path, language=lang, source_bytes=raw, parsed=parsed)
        )
        files_in.append(
            repository_store.FilePersistInput(
                path=path,
                language=lang,
                size_bytes=len(raw),
                content_sha256=f"sha-{path}",
                line_count=max(1, src.count("\n") + 1),
                parse_status=parsed.parse_status,
                parse_error=parsed.parse_error,
            )
        )
        for idx, ch in enumerate(
            chunk_parsed_file(
                file_path=path,
                source_bytes=raw,
                parsed=parsed,
                commit_sha="synth-v1",
                config=chunk_cfg,
            )
        ):
            chunks_in.append(
                repository_store.ChunkPersistInput(
                    file_path=path,
                    chunk_uid=ch.chunk_uid,
                    chunk_index=idx,
                    source_text=ch.source_text,
                    chunk_type=ch.chunk_type,
                    qualified_name=ch.qualified_name,
                    start_line=ch.start_line,
                    end_line=ch.end_line,
                    start_byte=ch.start_byte,
                    end_byte=ch.end_byte,
                    content_sha256=ch.content_sha256,
                    char_count=ch.char_count,
                    metadata_json=ch.metadata,
                )
            )
        for sym in parsed.symbols:
            symbols_in.append(
                repository_store.SymbolPersistInput(
                    file_path=path,
                    name=sym.name,
                    qualified_name=sym.qualified_name,
                    symbol_type=sym.symbol_type,
                    scope=sym.scope,
                    signature=sym.signature,
                    docstring=sym.docstring,
                    start_line=sym.start_line,
                    end_line=sym.end_line,
                    start_byte=sym.start_byte,
                    end_byte=sym.end_byte,
                    metadata_json=dict(sym.metadata),
                )
            )

    graph_res = build_snapshot_dependency_graph(
        parsed_files=parsed_inputs,
        go_module_path=parse_go_module_path(go_mod),
    )

    predicted = {
        (e.edge_type, e.source_node_key, e.target_node_key, e.target_kind)
        for e in graph_res.edges
    }
    matched = expected_edges & predicted
    missed = sorted(expected_edges - predicted)
    extra = sorted(predicted - expected_edges)
    precision = len(matched) / len(predicted) if predicted else 0.0
    recall = len(matched) / len(expected_edges) if expected_edges else 0.0

    # Persist into DB to evaluate Tarjan SCC cycle detection and impact accuracy end-to-end
    with db.session_scope() as session:
        repo = repository_store.upsert_repository(
            session,
            canonical_url="https://github.com/repolens-bench/synthetic-polyglot",
            owner="repolens-bench",
            name="synthetic-polyglot",
        )
        snap = repository_store.publish_snapshot_atomically(
            session,
            repository_id=repo.id,
            commit_sha="synth-v1",
            branch_or_ref="main",
            parser_config_version=chunk_cfg.parser_config_version,
            chunk_config=chunk_cfg.to_dict(),
            started_at=datetime.now(UTC),
            clone_duration_ms=0.0,
            parse_duration_ms=0.0,
            persist_started_at=time.perf_counter(),
            skipped_file_count=0,
            failed_file_count=0,
            files=files_in,
            chunks=chunks_in,
            symbols=symbols_in,
            graph_nodes=graph_res.nodes,
            graph_edges=graph_res.edges,
        )
        session.commit()
        snap_id = snap.id

        file_cycles, _, _ = detect_cycles(session, snapshot_id=snap_id, node_type="file")
        sym_cycles, _, _ = detect_cycles(session, snapshot_id=snap_id, node_type="symbol")
        file_cycle_sets = [{n.label for n in c.nodes} for c in file_cycles]
        sym_cycle_sets = [{n.label for n in c.nodes} for c in sym_cycles]

        imp_py = analyze_impact(session, snapshot_id=snap_id, file_path="py/base.py", max_depth=3)
        imp_ts = analyze_impact(
            session, snapshot_id=snap_id, file_path="ts/contracts.ts", max_depth=3
        )
        imp_go = analyze_impact(
            session, snapshot_id=snap_id, file_path="go/core/core.go", max_depth=3
        )

    impact_checks = {
        "py/base.py_impacted_worker": any(
            n.label == "py/worker.py" for n in imp_py.direct_dependents
        ),
        "ts/contracts.ts_impacted_client": any(
            n.label == "ts/client.ts" for n in imp_ts.direct_dependents
        ),
        "go/core/core.go_impacted_main": any(
            n.label == "go/app/main.go" for n in imp_go.direct_dependents
        ),
    }

    return {
        "ground_truth_edges": len(expected_edges),
        "predicted_edges": len(predicted),
        "matched_edges": len(matched),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "missed_edges": [list(x) for x in missed],
        "extra_edges": [list(x) for x in extra],
        "cycle_detection": {
            "expected_file_cycle_found": {"py/cycle_x.py", "py/cycle_y.py"} in file_cycle_sets,
            "expected_symbol_cycle_found": {"fx", "fy"} in sym_cycle_sets,
            "file_cycles_detected": len(file_cycle_sets),
            "symbol_cycles_detected": len(sym_cycle_sets),
        },
        "impact_analysis_accuracy": {
            "checks": impact_checks,
            "accuracy": round(sum(1 for v in impact_checks.values() if v) / len(impact_checks), 4),
        },
    }


async def _evaluate_graph_assisted_rag(
    db: Database,
    settings: Settings,
    indexed_repos: list[IndexedGraphRepo],
) -> dict[str, Any]:
    """Compare ordinary vs graph-assisted RAG on dependency-related questions (offline double)."""
    emb_provider = DeterministicTestEmbeddingProvider(
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        config_version=settings.embedding_config_version,
        max_batch_size=settings.embedding_batch_size,
    )
    gen_provider = DeterministicTestGenerationProvider()
    by_name = {r.name: r for r in indexed_repos}
    its_repo = by_name["pallets/itsdangerous"]
    click_repo = by_name["pallets/click"]

    # Ensure offline embeddings exist for both snapshots
    pipeline = EmbeddingPipeline(settings=settings, db=db, provider_factory=lambda _s: emb_provider)
    for r in (its_repo, click_repo):
        with db.session_scope() as session:
            from repolens_api.db import embedding_store

            state = embedding_store.get_snapshot_embedding_state(
                session,
                snapshot_id=r.snapshot_id,
                model_name=emb_provider.model_name,
                dimensions=emb_provider.dimensions,
                config_version=emb_provider.config_version,
            )
            if state is None or state.status != "ready":
                job = embedding_store.create_embedding_job(
                    session,
                    repository_id=r.repository_id,
                    snapshot_id=r.snapshot_id,
                    model_name=emb_provider.model_name,
                    dimensions=emb_provider.dimensions,
                    config_version=emb_provider.config_version,
                    max_attempts=1,
                )
                claimed = embedding_store.claim_embedding_job(
                    session, job_id=job.id, worker_id="p4-bench"
                )
                assert claimed is not None and claimed.attempt_token is not None
                job_id, tok = claimed.id, claimed.attempt_token
            else:
                job_id, tok = None, None
        if job_id is not None and tok is not None:
            await pipeline.execute_claimed_job(job_id, attempt_token=tok)

    dep_questions = [
        (its_repo, "What does Signer.derive_key depend on and how does URLSafeTimedSerializer use Signer?"),
        (its_repo, "Which module defines BadTimeSignature and how does SignatureExpired inherit from it?"),
        (its_repo, "How does URLSafeSerializerMixin.load_payload invoke base64_decode and want_bytes?"),
        (click_repo, "How does Group inherit from Command in Click core.py?"),
        (click_repo, "How does CliRunner.invoke call Context and Command in Click?"),
    ]

    retriever = HybridRetriever(settings=settings, db=db, embedding_provider=emb_provider)
    rag_ordinary = RagService(settings=settings, retriever=retriever, generator=gen_provider, db=None)
    rag_graph = RagService(settings=settings, retriever=retriever, generator=gen_provider, db=db)

    ord_verified = 0
    graph_verified = 0
    total_graph_edges_injected = 0
    ord_latencies: list[float] = []
    graph_latencies: list[float] = []

    for repo, question in dep_questions:
        r_ord = await rag_ordinary.ask(
            repository_id=repo.repository_id,
            owner=repo.owner,
            name=repo.repo_name,
            canonical_url=repo.canonical_url,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            question=question,
            mode="hybrid",
        )
        r_gr = await rag_graph.ask(
            repository_id=repo.repository_id,
            owner=repo.owner,
            name=repo.repo_name,
            canonical_url=repo.canonical_url,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            question=question,
            mode="hybrid",
        )
        if not r_ord.insufficient_evidence and len(r_ord.citations) > 0:
            ord_verified += 1
        if not r_gr.insufficient_evidence and len(r_gr.citations) > 0:
            graph_verified += 1
        total_graph_edges_injected += r_gr.graph_context_edges_count
        ord_latencies.append(r_ord.total_ms)
        graph_latencies.append(r_gr.total_ms)

    return {
        "provider_name": "deterministic_test",
        "questions_evaluated": len(dep_questions),
        "ordinary_rag": {
            "verified_answered": ord_verified,
            "latency": summarize_ms(ord_latencies),
        },
        "graph_assisted_rag": {
            "verified_answered": graph_verified,
            "total_graph_edges_injected": total_graph_edges_injected,
            "avg_graph_edges_per_query": round(total_graph_edges_injected / len(dep_questions), 2),
            "latency": summarize_ms(graph_latencies),
        },
    }


async def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    settings = Settings(_env_file=None, embedding_provider="deterministic_test")
    db = Database(settings.database_url.get_secret_value())
    try:
        synth_metrics = _evaluate_synthetic_ground_truth(db, settings)

        repos_dir = pathlib.Path(args.repos_dir) if args.repos_dir else None
        temp_root = pathlib.Path(tempfile.mkdtemp(prefix="repolens_p4_bench_"))
        indexed_repos: list[IndexedGraphRepo] = []
        try:
            for spec in REAL_REPOS:
                checkout = _ensure_checkout(spec, repos_dir, temp_root)
                indexed = _index_repo_with_graph(
                    db, settings, spec=spec, checkout_dir=checkout
                )
                indexed_repos.append(indexed)
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

        repo_reports: list[dict[str, Any]] = []
        with db.session_scope() as session:
            nodes_bytes = int(
                session.execute(text("SELECT pg_total_relation_size('graph_nodes')")).scalar_one()
            )
            edges_bytes = int(
                session.execute(text("SELECT pg_total_relation_size('graph_edges')")).scalar_one()
            )

            for r in indexed_repos:
                total_edges = max(1, r.edge_count)
                hub_nodes = list(
                    session.scalars(
                        select(GraphNode)
                        .where(
                            GraphNode.snapshot_id == r.snapshot_id,
                            GraphNode.is_external.is_(False),
                            GraphNode.is_unresolved.is_(False),
                        )
                        .order_by((GraphNode.in_degree + GraphNode.out_degree).desc())
                        .limit(8)
                    )
                )
                depth_latencies: dict[str, dict[str, float]] = {}
                for d in (1, 2, 3):
                    lat_list: list[float] = []
                    for hn in hub_nodes:
                        t0 = time.perf_counter()
                        explore_neighborhood(
                            session,
                            snapshot_id=r.snapshot_id,
                            root_node_id=hn.id,
                            depth=d,
                            max_nodes=120,
                            max_edges=300,
                        )
                        lat_list.append((time.perf_counter() - t0) * 1000.0)
                    depth_latencies[f"depth_{d}"] = summarize_ms(lat_list)

                t_cyc = time.perf_counter()
                _cycles, cyc_count, _ = detect_cycles(
                    session, snapshot_id=r.snapshot_id, node_type="file"
                )
                cycle_ms = round((time.perf_counter() - t_cyc) * 1000.0, 2)

                t_imp = time.perf_counter()
                if hub_nodes:
                    analyze_impact(session, snapshot_id=r.snapshot_id, node_id=hub_nodes[0].id)
                impact_ms = round((time.perf_counter() - t_imp) * 1000.0, 2)

                if len(hub_nodes) >= 2:
                    t_path = time.perf_counter()
                    find_shortest_dependency_path(
                        session,
                        snapshot_id=r.snapshot_id,
                        source_node_id=hub_nodes[1].id,
                        target_node_id=hub_nodes[0].id,
                    )
                    path_ms = round((time.perf_counter() - t_path) * 1000.0, 2)
                else:
                    path_ms = 0.0

                repo_reports.append(
                    {
                        "repository": r.name,
                        "commit_sha": r.commit_sha,
                        "files": r.file_count,
                        "symbols": r.symbol_count,
                        "nodes": r.node_count,
                        "edges": r.edge_count,
                        "extract_ms": r.extract_ms,
                        "persist_ms": r.persist_ms,
                        "resolved_internal": r.resolved_internal,
                        "resolved_external": r.resolved_external,
                        "ambiguous": r.ambiguous,
                        "unresolved": r.unresolved,
                        "resolution_rate": round(
                            (r.resolved_internal + r.resolved_external) / total_edges, 4
                        ),
                        "unresolved_and_ambiguous_rate": round(
                            (r.unresolved + r.ambiguous) / total_edges, 4
                        ),
                        "duplicate_edges_collapsed": r.duplicate_collapsed,
                        "file_cycle_count": cyc_count,
                        "cycle_detection_ms": cycle_ms,
                        "impact_ms": impact_ms,
                        "shortest_path_ms": path_ms,
                        "traversal_latency_by_depth": depth_latencies,
                    }
                )

        rag_cmp = await _evaluate_graph_assisted_rag(db, settings, indexed_repos)

        return {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "environment": {
                "platform": platform.platform(),
                "python_version": platform.python_version(),
                "cpu_count": os.cpu_count(),
                "is_live_gemini": False,
            },
            "storage_overhead": {
                "global_graph_nodes_bytes": nodes_bytes,
                "global_graph_edges_bytes": edges_bytes,
                "total_graph_storage_bytes": nodes_bytes + edges_bytes,
            },
            "synthetic_ground_truth": synth_metrics,
            "repositories": repo_reports,
            "graph_assisted_vs_ordinary_rag": rag_cmp,
        }
    finally:
        db.dispose()


def _write_outputs(report: dict[str, Any], json_path: pathlib.Path, csv_path: pathlib.Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "repository",
                "commit_sha",
                "files",
                "nodes",
                "edges",
                "extract_ms",
                "persist_ms",
                "resolution_rate",
                "unresolved_rate",
                "file_cycles",
                "depth1_med_ms",
                "depth2_med_ms",
                "depth2_p95_ms",
                "depth3_p95_ms",
            ]
        )
        for r in report["repositories"]:
            t = r["traversal_latency_by_depth"]
            writer.writerow(
                [
                    r["repository"],
                    r["commit_sha"],
                    r["files"],
                    r["nodes"],
                    r["edges"],
                    r["extract_ms"],
                    r["persist_ms"],
                    r["resolution_rate"],
                    r["unresolved_and_ambiguous_rate"],
                    r["file_cycle_count"],
                    t["depth_1"]["median_ms"],
                    t["depth_2"]["median_ms"],
                    t["depth_2"]["p95_ms"],
                    t["depth_3"]["p95_ms"],
                ]
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run RepoLens Phase 4 dependency graph benchmark.")
    parser.add_argument(
        "--output-json",
        default=str(REPO_ROOT / "benchmarks" / "results" / "phase4_graph_benchmark.json"),
    )
    parser.add_argument(
        "--output-csv",
        default=str(REPO_ROOT / "benchmarks" / "results" / "phase4_graph_benchmark.csv"),
    )
    parser.add_argument("--repos-dir", default=None)
    args = parser.parse_args()
    report = asyncio.run(run_benchmark(args))
    _write_outputs(report, pathlib.Path(args.output_json), pathlib.Path(args.output_csv))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
