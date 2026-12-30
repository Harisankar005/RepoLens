"""Reproducible Phase 3 benchmark harness for RepoLens embeddings, retrieval, and RAG.

Usage:
    python benchmarks/run_phase3_benchmark.py \
        --dataset benchmarks/eval_dataset.json \
        --output-json benchmarks/results/phase3_retrieval_benchmark.json \
        --output-csv benchmarks/results/phase3_retrieval_benchmark.csv

By default, runs against live PostgreSQL using `deterministic_test` embedding and
generation providers so benchmarks are 100% reproducible offline and never incur
paid Gemini API charges without explicit `--live-gemini` opt-in and credentials.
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

# Allow running directly without editable install when executed from repo root.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from sqlalchemy import text

from repolens_api.ai.embeddings import (
    DeterministicTestEmbeddingProvider,
    EmbeddingProvider,
    build_embedding_provider,
)
from repolens_api.core.config import Settings
from repolens_api.db import embedding_store, repository_store
from repolens_api.db.session import Database
from repolens_api.indexing import ChunkConfig, chunk_parsed_file, detect_language, parse_source_bytes
from repolens_api.ingestion.file_filter import discover_eligible_files
from repolens_api.rag.citations import validate_citations
from repolens_api.rag.generator import (
    DeterministicTestGenerationProvider,
    GeminiGenerationProvider,
    GenerationProvider,
)
from repolens_api.rag.service import RagService
from repolens_api.retrieval.models import RetrievalMode, VectorSearchMode
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker.embedding_pipeline import EmbeddingPipeline


@dataclass(frozen=True)
class IndexedBenchmarkRepo:
    name: str
    owner: str
    repo_name: str
    canonical_url: str
    commit_sha: str
    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    file_count: int
    chunk_count: int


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


def summarize_latencies(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean_ms": 0.0, "median_ms": 0.0, "p95_ms": 0.0, "stdev_ms": 0.0}
    return {
        "mean_ms": round(statistics.mean(values), 3),
        "median_ms": round(statistics.median(values), 3),
        "p95_ms": round(percentile(values, 95.0), 3),
        "stdev_ms": round(statistics.stdev(values), 3) if len(values) > 1 else 0.0,
    }


def _ensure_pinned_checkout(
    repo_spec: dict[str, str],
    repos_dir: pathlib.Path | None,
    temp_root: pathlib.Path,
) -> pathlib.Path:
    owner, repo_name = repo_spec["name"].split("/", 1)
    commit_sha = repo_spec["commit_sha"]
    repo_url = repo_spec["repo_url"]

    if repos_dir is not None:
        candidate = repos_dir / repo_name
        if not candidate.exists():
            candidate = repos_dir / f"{owner}__{repo_name}"
        if candidate.exists():
            head = subprocess.run(
                ["git", "-C", str(candidate), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if head == commit_sha:
                return candidate

    dest = temp_root / repo_name
    if dest.exists():
        shutil.rmtree(dest)
    subprocess.run(
        ["git", "clone", "--quiet", "--filter=blob:none", repo_url, str(dest)],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(dest), "checkout", "--quiet", commit_sha],
        check=True,
    )
    return dest


def _index_checkout_snapshot(
    db: Database,
    settings: Settings,
    *,
    repo_spec: dict[str, str],
    checkout_dir: pathlib.Path,
) -> IndexedBenchmarkRepo:
    owner, repo_name = repo_spec["name"].split("/", 1)
    canonical_url = f"https://github.com/{owner}/{repo_name}"
    commit_sha = repo_spec["commit_sha"]

    discovery = discover_eligible_files(
        checkout_dir,
        max_file_count=settings.max_file_count,
        max_file_size_bytes=settings.max_file_size_bytes,
        max_total_indexed_bytes=settings.max_total_indexed_bytes,
    )
    chunk_config = ChunkConfig(
        max_chars=settings.chunk_max_chars,
        min_chars=settings.chunk_min_chars,
        overlap_chars=settings.chunk_overlap_chars,
    )

    files_input: list[repository_store.FilePersistInput] = []
    chunks_input: list[repository_store.ChunkPersistInput] = []
    symbols_input: list[repository_store.SymbolPersistInput] = []
    failed_file_count = 0

    for item in discovery.eligible_files:
        rel_path = item.relative_path
        file_bytes = item.raw_bytes
        language = detect_language(rel_path)
        parsed = parse_source_bytes(file_bytes, language=language)
        if parsed.parse_status == "failed":
            failed_file_count += 1
        files_input.append(
            repository_store.FilePersistInput(
                path=rel_path,
                language=language,
                size_bytes=item.size_bytes,
                content_sha256=item.content_sha256,
                line_count=item.line_count,
                parse_status=parsed.parse_status,
                parse_error=parsed.parse_error,
            )
        )
        generated_chunks = chunk_parsed_file(
            file_path=rel_path,
            source_bytes=file_bytes,
            parsed=parsed,
            commit_sha=commit_sha,
            config=chunk_config,
        )
        for idx, ch in enumerate(generated_chunks):
            chunks_input.append(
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
            symbols_input.append(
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
                    metadata_json=sym.metadata,
                )
            )

    with db.session_scope() as session:
        repo = repository_store.upsert_repository(
            session,
            canonical_url=canonical_url,
            owner=owner,
            name=repo_name,
        )
        snapshot = repository_store.publish_snapshot_atomically(
            session,
            repository_id=repo.id,
            commit_sha=commit_sha,
            branch_or_ref=commit_sha,
            parser_config_version=chunk_config.parser_config_version,
            chunk_config={
                "max_chars": settings.chunk_max_chars,
                "min_chars": settings.chunk_min_chars,
                "overlap_chars": settings.chunk_overlap_chars,
            },
            started_at=datetime.now(UTC),
            clone_duration_ms=0.0,
            parse_duration_ms=0.0,
            persist_started_at=time.perf_counter(),
            skipped_file_count=discovery.skipped_count,
            failed_file_count=failed_file_count,
            files=files_input,
            chunks=chunks_input,
            symbols=symbols_input,
        )
        session.commit()
        return IndexedBenchmarkRepo(
            name=repo_spec["name"],
            owner=owner,
            repo_name=repo_name,
            canonical_url=canonical_url,
            commit_sha=commit_sha,
            repository_id=repo.id,
            snapshot_id=snapshot.id,
            file_count=len(files_input),
            chunk_count=len(chunks_input),
        )


async def _embed_snapshot_cold_and_warm(
    db: Database,
    settings: Settings,
    *,
    repo_spec: dict[str, str],
    checkout_dir: pathlib.Path,
    indexed: IndexedBenchmarkRepo,
    provider: EmbeddingProvider,
) -> dict[str, Any]:
    # Clean any pre-existing embeddings for this repository so Pass 1 measures true
    # cold first-pass embedding (showing only intra-snapshot input deduplication).
    with db.session_scope() as session:
        session.execute(
            text("DELETE FROM chunk_embeddings WHERE repository_id = :rid"),
            {"rid": indexed.repository_id},
        )
        session.execute(
            text("DELETE FROM snapshot_embedding_states WHERE repository_id = :rid"),
            {"rid": indexed.repository_id},
        )
        session.execute(
            text("DELETE FROM embedding_jobs WHERE repository_id = :rid"),
            {"rid": indexed.repository_id},
        )
        session.commit()

    pipeline = EmbeddingPipeline(
        settings=settings,
        db=db,
        provider_factory=lambda _s: provider,
    )

    with db.session_scope() as session:
        job1 = embedding_store.create_embedding_job(
            session,
            repository_id=indexed.repository_id,
            snapshot_id=indexed.snapshot_id,
            model_name=provider.model_name,
            dimensions=provider.dimensions,
            config_version=provider.config_version,
            max_attempts=1,
        )
        session.commit()
        claimed1 = embedding_store.claim_embedding_job(
            session, job_id=job1.id, worker_id="bench-worker"
        )
        session.commit()
        assert claimed1 is not None and claimed1.attempt_token is not None
        t0 = time.perf_counter()
        res1 = await pipeline.execute_claimed_job(
            claimed1.id, attempt_token=claimed1.attempt_token
        )
        pass1_ms = (time.perf_counter() - t0) * 1000.0

    # Pass 2: Publish a second snapshot of the same commit to measure cross-snapshot
    # input_hash cache deduplication and wall-clock savings.
    snap2 = _index_checkout_snapshot(
        db, settings, repo_spec=repo_spec, checkout_dir=checkout_dir
    )
    with db.session_scope() as session:
        job2 = embedding_store.create_embedding_job(
            session,
            repository_id=snap2.repository_id,
            snapshot_id=snap2.snapshot_id,
            model_name=provider.model_name,
            dimensions=provider.dimensions,
            config_version=provider.config_version,
            max_attempts=1,
        )
        session.commit()
        claimed2 = embedding_store.claim_embedding_job(
            session, job_id=job2.id, worker_id="bench-worker"
        )
        session.commit()
        assert claimed2 is not None and claimed2.attempt_token is not None
        t1 = time.perf_counter()
        res2 = await pipeline.execute_claimed_job(
            claimed2.id, attempt_token=claimed2.attempt_token
        )
        pass2_ms = (time.perf_counter() - t1) * 1000.0

    # Clean up the temporary warm-cache snapshot and point repository back to primary snapshot.
    with db.session_scope() as session:
        job1_row = embedding_store.get_embedding_job(session, res1.job_id)
        job2_row = embedding_store.get_embedding_job(session, res2.job_id)
        assert job1_row is not None and job2_row is not None
        session.execute(
            text(
                "UPDATE repositories SET latest_snapshot_id = :sid WHERE id = :rid"
            ),
            {"sid": indexed.snapshot_id, "rid": indexed.repository_id},
        )
        session.execute(
            text("DELETE FROM chunk_embeddings WHERE snapshot_id = :sid"),
            {"sid": snap2.snapshot_id},
        )
        session.execute(
            text("DELETE FROM snapshot_embedding_states WHERE snapshot_id = :sid"),
            {"sid": snap2.snapshot_id},
        )
        session.execute(
            text("DELETE FROM embedding_jobs WHERE snapshot_id = :sid"),
            {"sid": snap2.snapshot_id},
        )
        session.execute(
            text("DELETE FROM snapshots WHERE id = :sid"),
            {"sid": snap2.snapshot_id},
        )
        session.commit()

        size_row = session.execute(
            text(
                """
                SELECT
                    COUNT(*) AS repo_rows,
                    pg_total_relation_size('chunk_embeddings') AS table_total_bytes,
                    pg_relation_size('ix_chunk_embeddings_hnsw_1536') AS hnsw_index_bytes,
                    pg_relation_size('ix_code_chunks_search_tsv_gin') AS tsv_index_bytes
                FROM chunk_embeddings
                WHERE repository_id = :rid
                """
            ),
            {"rid": indexed.repository_id},
        ).mappings().one()

    eligible_chunks = int(job1_row.eligible_chunks)
    total_chunks = int(job1_row.total_chunks)
    cache_hit_rate_pass1 = (
        res1.cache_hits / eligible_chunks if eligible_chunks else 0.0
    )
    cache_hit_rate_pass2 = (
        res2.cache_hits / int(job2_row.eligible_chunks) if job2_row.eligible_chunks else 0.0
    )
    throughput = (
        eligible_chunks / (pass1_ms / 1000.0) if pass1_ms > 0 else 0.0
    )
    return {
        "repository": indexed.name,
        "files": indexed.file_count,
        "total_chunks": total_chunks,
        "eligible_chunks": eligible_chunks,
        "unique_inputs_pass1": res1.unique_inputs,
        "cache_hits_pass1": res1.cache_hits,
        "cache_hit_rate_pass1": round(cache_hit_rate_pass1, 4),
        "provider_requests_pass1": res1.provider_requests,
        "total_tokens_pass1": res1.total_tokens,
        "estimated_cost_usd_pass1": round(res1.estimated_cost_usd, 6),
        "pass1_elapsed_ms": round(pass1_ms, 2),
        "pass1_throughput_chunks_per_sec": round(throughput, 2),
        "cache_hits_pass2_warm": res2.cache_hits,
        "cache_hit_rate_pass2_warm": round(cache_hit_rate_pass2, 4),
        "provider_requests_pass2_warm": res2.provider_requests,
        "pass2_elapsed_ms": round(pass2_ms, 2),
        "time_saved_on_repeat_ms": round(max(0.0, pass1_ms - pass2_ms), 2),
        "embedding_rows": int(size_row["repo_rows"]),
        "global_chunk_embeddings_bytes": int(size_row["table_total_bytes"]),
        "global_hnsw_index_bytes": int(size_row["hnsw_index_bytes"]),
        "global_tsv_index_bytes": int(size_row["tsv_index_bytes"]),
    }


def _spans_overlap(
    chunk_file: str, chunk_start: int, chunk_end: int, span: dict[str, Any]
) -> bool:
    return (
        chunk_file == span["file_path"]
        and min(chunk_end, int(span["end_line"])) >= max(chunk_start, int(span["start_line"]))
    )


def _score_retrieval_query(
    chunks: list[Any],
    gt_spans: list[dict[str, Any]],
) -> dict[str, Any]:
    if not gt_spans:
        return {"recall@5": None, "recall@10": None, "mrr": None, "ndcg@10": None}

    matched_at_5: set[int] = set()
    matched_at_10: set[int] = set()
    first_hit_rank: int | None = None
    dcg_at_10 = 0.0
    credited_for_dcg: set[int] = set()

    for idx, ch in enumerate(chunks[:10], start=1):
        chunk_best_rel = 0
        matched_span_idx: int | None = None
        for span_idx, span in enumerate(gt_spans):
            if _spans_overlap(ch.file_path, ch.start_line, ch.end_line, span):
                matched_at_10.add(span_idx)
                if idx <= 5:
                    matched_at_5.add(span_idx)
                if first_hit_rank is None:
                    first_hit_rank = idx
                if span_idx not in credited_for_dcg:
                    rel = int(span.get("relevance", 1))
                    if rel > chunk_best_rel:
                        chunk_best_rel = rel
                        matched_span_idx = span_idx
        if matched_span_idx is not None and chunk_best_rel > 0:
            credited_for_dcg.add(matched_span_idx)
            dcg_at_10 += ((2**chunk_best_rel) - 1) / math.log2(idx + 1)

    ideal_rels = sorted((int(s.get("relevance", 1)) for s in gt_spans), reverse=True)[:10]
    idcg_at_10 = sum(
        ((2**rel) - 1) / math.log2(idx + 1) for idx, rel in enumerate(ideal_rels, start=1)
    )
    ndcg = (dcg_at_10 / idcg_at_10) if idcg_at_10 > 0 else 0.0
    return {
        "recall@5": len(matched_at_5) / len(gt_spans),
        "recall@10": len(matched_at_10) / len(gt_spans),
        "mrr": (1.0 / first_hit_rank) if first_hit_rank is not None else 0.0,
        "ndcg@10": ndcg,
    }


async def _evaluate_retrieval_mode(
    retriever: HybridRetriever,
    *,
    questions: list[dict[str, Any]],
    repos_by_name: dict[str, IndexedBenchmarkRepo],
    mode: RetrievalMode,
    vector_search_mode: VectorSearchMode,
    top_k: int = 10,
) -> dict[str, Any]:
    recall5_vals: list[float] = []
    recall10_vals: list[float] = []
    mrr_vals: list[float] = []
    ndcg_vals: list[float] = []
    embed_latencies: list[float] = []
    dense_db_latencies: list[float] = []
    lexical_db_latencies: list[float] = []
    total_latencies: list[float] = []
    failed_queries: list[dict[str, Any]] = []
    top10_ids_by_qid: dict[str, list[str]] = {}
    per_category: dict[str, list[float]] = {}

    for q in questions:
        repo = repos_by_name[q["repository"]]
        res = await retriever.retrieve(
            repository_id=repo.repository_id,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            query=q["question"],
            mode=mode,
            top_k=top_k,
            vector_search_mode=vector_search_mode,
        )
        embed_latencies.append(res.query_embedding_ms)
        dense_db_latencies.append(res.dense_db_ms)
        lexical_db_latencies.append(res.lexical_db_ms)
        total_latencies.append(res.total_ms)
        top10_ids_by_qid[q["id"]] = [str(ch.chunk_id) for ch in res.chunks[:10]]

        gt_spans = q.get("ground_truth_spans", [])
        if gt_spans and not q.get("should_abstain", False):
            scores = _score_retrieval_query(res.chunks, gt_spans)
            r5 = float(scores["recall@5"])
            r10 = float(scores["recall@10"])
            mrr = float(scores["mrr"])
            ndcg = float(scores["ndcg@10"])
            recall5_vals.append(r5)
            recall10_vals.append(r10)
            mrr_vals.append(mrr)
            ndcg_vals.append(ndcg)
            per_category.setdefault(q["category"], []).append(r10)
            if r10 == 0.0:
                failed_queries.append(
                    {
                        "id": q["id"],
                        "repository": q["repository"],
                        "category": q["category"],
                        "question": q["question"],
                        "expected_files": sorted({s["file_path"] for s in gt_spans}),
                        "top3_retrieved_files": [c.file_path for c in res.chunks[:3]],
                    }
                )

    n_ans = len(recall10_vals)
    return {
        "mode": mode,
        "vector_search_mode": vector_search_mode,
        "total_queries": len(questions),
        "answerable_queries": n_ans,
        "recall_at_5": round(sum(recall5_vals) / n_ans, 4) if n_ans else 0.0,
        "recall_at_10": round(sum(recall10_vals) / n_ans, 4) if n_ans else 0.0,
        "mrr": round(sum(mrr_vals) / n_ans, 4) if n_ans else 0.0,
        "ndcg_at_10": round(sum(ndcg_vals) / n_ans, 4) if n_ans else 0.0,
        "category_recall_at_10": {
            cat: round(sum(vals) / len(vals), 4) for cat, vals in sorted(per_category.items())
        },
        "latency": {
            "query_embedding": summarize_latencies(embed_latencies),
            "dense_db": summarize_latencies(dense_db_latencies),
            "lexical_db": summarize_latencies(lexical_db_latencies),
            "total_retrieval": summarize_latencies(total_latencies),
        },
        "failed_queries_count": len(failed_queries),
        "failed_queries": failed_queries,
        "_top10_ids_by_qid": top10_ids_by_qid,
    }


async def _evaluate_rag(
    rag_service: RagService,
    *,
    questions: list[dict[str, Any]],
    repos_by_name: dict[str, IndexedBenchmarkRepo],
) -> dict[str, Any]:
    e2e_latencies: list[float] = []
    gen_latencies: list[float] = []
    total_citations = 0
    valid_citations = 0
    precision_scores: list[float] = []
    recall_scores: list[float] = []
    abstention_tp = 0
    abstention_fp = 0
    abstention_fn = 0
    abstention_tn = 0
    unsupported_count = 0
    stream_ok = 0

    for q in questions:
        repo = repos_by_name[q["repository"]]
        res = await rag_service.ask(
            repository_id=repo.repository_id,
            owner=repo.owner,
            name=repo.repo_name,
            canonical_url=repo.canonical_url,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            question=q["question"],
            mode="hybrid",
        )
        e2e_latencies.append(res.total_ms)
        gen_latencies.append(res.generation_ms)

        # Independent mechanical citation validation check.
        vcheck = validate_citations(
            res.answer,
            context=res.context,
            repository_id=repo.repository_id,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
        )
        total_citations += len(res.citations)
        valid_citations += len(vcheck.citations)

        should_abstain = bool(q.get("should_abstain", False))
        if should_abstain:
            if res.insufficient_evidence:
                abstention_tp += 1
            else:
                abstention_fn += 1
        else:
            if res.insufficient_evidence:
                abstention_fp += 1
            else:
                abstention_tn += 1

        if (not res.insufficient_evidence) and (len(vcheck.citations) == 0 or not vcheck.is_valid):
            unsupported_count += 1

        gt_spans = q.get("ground_truth_spans", [])
        if (not should_abstain) and gt_spans:
            if res.citations:
                matched_cites = sum(
                    1
                    for c in res.citations
                    if any(_spans_overlap(c.file_path, c.start_line, c.end_line, g) for g in gt_spans)
                )
                precision_scores.append(matched_cites / len(res.citations))
            else:
                precision_scores.append(0.0)
            matched_spans = sum(
                1
                for g in gt_spans
                if any(_spans_overlap(c.file_path, c.start_line, c.end_line, g) for c in res.citations)
            )
            recall_scores.append(matched_spans / len(gt_spans))

        # Verify SSE streaming lifecycle completes with `done` event.
        saw_done = False
        saw_error = False
        async for ev in rag_service.ask_stream(
            repository_id=repo.repository_id,
            owner=repo.owner,
            name=repo.repo_name,
            canonical_url=repo.canonical_url,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            question=q["question"],
            mode="hybrid",
        ):
            if ev.event_type == "done":
                saw_done = True
            elif ev.event_type == "error":
                saw_error = True
        if saw_done and not saw_error:
            stream_ok += 1

    n_total = len(questions)
    n_pos = abstention_tp + abstention_fn  # positive class: genuinely unanswerable
    n_neg = abstention_tn + abstention_fp  # negative class: genuinely answerable
    abstention_acc = round((abstention_tp + abstention_tn) / n_total, 4) if n_total else None
    answerable_acc = round(abstention_tn / n_neg, 4) if n_neg else None
    abstention_prec = (
        round(abstention_tp / (abstention_tp + abstention_fp), 4)
        if (abstention_tp + abstention_fp)
        else 0.0
    )
    abstention_rec = round(abstention_tp / n_pos, 4) if n_pos else None
    balanced_acc = (
        round(0.5 * ((abstention_tn / n_neg) + (abstention_tp / n_pos)), 4)
        if (n_pos > 0 and n_neg > 0)
        else None
    )
    return {
        "evaluated_queries": n_total,
        "provider_name": rag_service._generator.provider_name,
        "model_name": rag_service._generator.model_name,
        "human_verified_semantic_correctness": False,
        "citation_validity_rate": (
            round(valid_citations / total_citations, 4) if total_citations else 1.0
        ),
        "total_citations_emitted": total_citations,
        "verified_citations": valid_citations,
        "citation_precision_vs_ground_truth": (
            round(sum(precision_scores) / len(precision_scores), 4) if precision_scores else 0.0
        ),
        "citation_recall_vs_ground_truth": (
            round(sum(recall_scores) / len(recall_scores), 4) if recall_scores else 0.0
        ),
        "abstention": {
            "positive_class": "unanswerable (should_abstain=True)",
            "predicted_positive": "abstained (insufficient_evidence=True)",
            "accuracy": abstention_acc,
            "answerable_accuracy": answerable_acc,
            "precision": abstention_prec,
            "recall": abstention_rec,
            "balanced_accuracy": balanced_acc,
            "confusion_matrix": {
                "positive_class": "unanswerable (should_abstain=True)",
                "predicted_positive": "abstained (insufficient_evidence=True)",
                "tp_unanswerable_abstained": abstention_tp,
                "fn_unanswerable_answered": abstention_fn,
                "fp_answerable_abstained": abstention_fp,
                "tn_answerable_answered": abstention_tn,
                "tp": abstention_tp,
                "fn": abstention_fn,
                "fp": abstention_fp,
                "tn": abstention_tn,
            },
            "tp": abstention_tp,
            "fn": abstention_fn,
            "fp": abstention_fp,
            "tn": abstention_tn,
        },
        "unsupported_claim_rate": round(unsupported_count / n_total, 4) if n_total else 0.0,
        "streaming_completion_rate": round(stream_ok / n_total, 4) if n_total else 0.0,
        "latency": {
            "generation": summarize_latencies(gen_latencies),
            "end_to_end": summarize_latencies(e2e_latencies),
        },
    }


async def _evaluate_balanced_answerability(
    rag_service: RagService,
    *,
    questions: list[dict[str, Any]],
    repos_by_name: dict[str, IndexedBenchmarkRepo],
) -> dict[str, Any]:
    summary = await _evaluate_rag(
        rag_service,
        questions=questions,
        repos_by_name=repos_by_name,
    )
    per_class: dict[str, dict[str, int]] = {}
    details: list[dict[str, Any]] = []
    for q in questions:
        repo = repos_by_name[q["repository"]]
        res = await rag_service.ask(
            repository_id=repo.repository_id,
            owner=repo.owner,
            name=repo.repo_name,
            canonical_url=repo.canonical_url,
            snapshot_id=repo.snapshot_id,
            commit_sha=repo.commit_sha,
            question=q["question"],
            mode="hybrid",
        )
        cls = str(q.get("answerability_class", "unknown"))
        bucket = per_class.setdefault(cls, {"total": 0, "correct": 0})
        bucket["total"] += 1
        want_abstain = bool(q.get("should_abstain", False))
        correct = bool(res.insufficient_evidence) == want_abstain
        if correct:
            bucket["correct"] += 1
        details.append(
            {
                "id": q["id"],
                "repository": q["repository"],
                "answerability_class": cls,
                "should_abstain": want_abstain,
                "abstained": res.insufficient_evidence,
                "correct": correct,
                "grounding_status": res.grounding_status,
                "citations_count": len(res.citations),
            }
        )
    summary["per_class_accuracy"] = {
        k: {
            "total": v["total"],
            "correct": v["correct"],
            "accuracy": round(v["correct"] / v["total"], 4) if v["total"] else 0.0,
        }
        for k, v in sorted(per_class.items())
    }
    summary["details"] = details
    return summary


async def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    dataset_path = pathlib.Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    settings = Settings()

    if args.live_gemini:
        key = settings.gemini_api_key.get_secret_value()
        if not key:
            raise SystemExit("GEMINI_API_KEY must be set when using --live-gemini.")
        emb_provider: EmbeddingProvider = build_embedding_provider(
            settings.model_copy(update={"embedding_provider": "gemini"})
        )
        gen_provider: GenerationProvider = GeminiGenerationProvider(
            api_key=key,
            model_name=settings.gemini_generation_model,
            timeout_seconds=settings.gemini_generation_timeout_seconds,
            max_output_tokens=settings.gemini_generation_max_output_tokens,
            temperature=settings.gemini_generation_temperature,
        )
    else:
        emb_provider = DeterministicTestEmbeddingProvider(
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
            max_batch_size=settings.embedding_batch_size,
        )
        gen_provider = DeterministicTestGenerationProvider()

    db = Database(settings.database_url.get_secret_value())
    try:
        with db.session_scope() as session:
            session.execute(text("SELECT 1"))
            pgvector_version = session.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar_one()

        repos_dir = pathlib.Path(args.repos_dir) if args.repos_dir else None
        temp_root = pathlib.Path(tempfile.mkdtemp(prefix="repolens_p3_bench_"))
        try:
            repos_by_name: dict[str, IndexedBenchmarkRepo] = {}
            embedding_results: list[dict[str, Any]] = []
            for repo_spec in dataset["repositories"]:
                checkout_dir = _ensure_pinned_checkout(repo_spec, repos_dir, temp_root)
                indexed = _index_checkout_snapshot(
                    db, settings, repo_spec=repo_spec, checkout_dir=checkout_dir
                )
                repos_by_name[repo_spec["name"]] = indexed
                emb_metrics = await _embed_snapshot_cold_and_warm(
                    db,
                    settings,
                    repo_spec=repo_spec,
                    checkout_dir=checkout_dir,
                    indexed=indexed,
                    provider=emb_provider,
                )
                embedding_results.append(emb_metrics)
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

        retriever = HybridRetriever(
            settings=settings, db=db, embedding_provider=emb_provider
        )
        rag_service = RagService(
            settings=settings, retriever=retriever, generator=gen_provider
        )

        all_questions: list[dict[str, Any]] = dataset["questions"]
        dev_questions = [q for q in all_questions if q["split"] == "dev"]
        held_out_questions = [q for q in all_questions if q["split"] == "held_out"]

        # Warmup 3 dev queries so DB caches and HNSW pages are initialized consistently.
        for q in dev_questions[:3]:
            repo = repos_by_name[q["repository"]]
            await retriever.retrieve(
                repository_id=repo.repository_id,
                snapshot_id=repo.snapshot_id,
                commit_sha=repo.commit_sha,
                query=q["question"],
                mode="hybrid",
                top_k=10,
            )

        held_out_retrieval: dict[str, Any] = {}
        for mode_name, vec_mode in [
            ("lexical", "hnsw"),
            ("dense", "hnsw"),
            ("dense_exact", "exact"),
            ("hybrid", "hnsw"),
        ]:
            mode_arg: RetrievalMode = (
                "dense" if mode_name == "dense_exact" else mode_name  # type: ignore[assignment]
            )
            vec_arg: VectorSearchMode = "exact" if vec_mode == "exact" else "hnsw"
            held_out_retrieval[mode_name] = await _evaluate_retrieval_mode(
                retriever,
                questions=held_out_questions,
                repos_by_name=repos_by_name,
                mode=mode_arg,
                vector_search_mode=vec_arg,
                top_k=10,
            )

        # Compute HNSW vs Exact top-10 overlap.
        hnsw_ids = held_out_retrieval["dense"].pop("_top10_ids_by_qid")
        exact_ids = held_out_retrieval["dense_exact"].pop("_top10_ids_by_qid")
        held_out_retrieval["lexical"].pop("_top10_ids_by_qid", None)
        held_out_retrieval["hybrid"].pop("_top10_ids_by_qid", None)
        overlaps: list[float] = []
        for qid, ex_list in exact_ids.items():
            if not ex_list:
                continue
            hw_set = set(hnsw_ids.get(qid, []))
            overlaps.append(len(hw_set & set(ex_list)) / len(ex_list))

        # Second timed pass on held-out hybrid to report run-to-run latency variability.
        hybrid_pass2 = await _evaluate_retrieval_mode(
            retriever,
            questions=held_out_questions,
            repos_by_name=repos_by_name,
            mode="hybrid",
            vector_search_mode="hnsw",
            top_k=10,
        )
        hybrid_pass2.pop("_top10_ids_by_qid", None)

        dev_hybrid = await _evaluate_retrieval_mode(
            retriever,
            questions=dev_questions,
            repos_by_name=repos_by_name,
            mode="hybrid",
            vector_search_mode="hnsw",
            top_k=10,
        )
        dev_hybrid.pop("_top10_ids_by_qid", None)

        rag_held_out = await _evaluate_rag(
            rag_service, questions=held_out_questions, repos_by_name=repos_by_name
        )
        rag_all_unanswerable = await _evaluate_rag(
            rag_service,
            questions=[q for q in all_questions if q.get("should_abstain", False)],
            repos_by_name=repos_by_name,
        )
        ans_path = pathlib.Path(args.answerability_dataset)
        rag_answerability_balanced: dict[str, Any] | None = None
        if ans_path.exists():
            ans_dataset = json.loads(ans_path.read_text(encoding="utf-8"))
            rag_answerability_balanced = await _evaluate_balanced_answerability(
                rag_service,
                questions=ans_dataset["questions"],
                repos_by_name=repos_by_name,
            )

        total_eligible = sum(r["eligible_chunks"] for r in embedding_results)
        total_unique = sum(r["unique_inputs_pass1"] for r in embedding_results)
        total_pass1_hits = sum(r["cache_hits_pass1"] for r in embedding_results)
        total_requests_pass1 = sum(r["provider_requests_pass1"] for r in embedding_results)
        total_pass2_hits = sum(r["cache_hits_pass2_warm"] for r in embedding_results)
        total_requests_pass2 = sum(r["provider_requests_pass2_warm"] for r in embedding_results)

        report = {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "dataset_version": dataset["dataset_version"],
            "environment": {
                "platform": platform.platform(),
                "python_version": platform.python_version(),
                "cpu_count": os.cpu_count(),
                "pgvector_version": str(pgvector_version),
                "embedding_provider": emb_provider.provider_name,
                "embedding_model": emb_provider.model_name,
                "embedding_dimensions": emb_provider.dimensions,
                "embedding_config_version": emb_provider.config_version,
                "generation_provider": gen_provider.provider_name,
                "generation_model": gen_provider.model_name,
                "rrf_k": settings.rag_rrf_k,
                "hnsw_ef_search": settings.rag_hnsw_ef_search,
                "hnsw_index_params": {"m": 16, "ef_construction": 64},
                "is_live_gemini": bool(args.live_gemini),
            },
            "relevance_matching_rule": (
                "Retrieved chunk overlaps ground-truth span iff chunk.file_path == span.file_path "
                "and min(chunk.end_line, span.end_line) >= max(chunk.start_line, span.start_line)."
            ),
            "embedding_summary": {
                "per_repository": embedding_results,
                "totals": {
                    "eligible_chunks": total_eligible,
                    "unique_inputs_pass1": total_unique,
                    "intra_snapshot_cache_hits_pass1": total_pass1_hits,
                    "pass1_cache_hit_rate": round(total_pass1_hits / total_eligible, 4)
                    if total_eligible
                    else 0.0,
                    "provider_requests_pass1": total_requests_pass1,
                    "warm_repeat_cache_hits_pass2": total_pass2_hits,
                    "warm_repeat_cache_hit_rate": round(total_pass2_hits / total_eligible, 4)
                    if total_eligible
                    else 0.0,
                    "warm_repeat_provider_requests_pass2": total_requests_pass2,
                },
            },
            "retrieval_held_out": held_out_retrieval,
            "hnsw_vs_exact_top10_overlap": round(sum(overlaps) / len(overlaps), 4)
            if overlaps
            else 0.0,
            "retrieval_held_out_hybrid_repeat_run": {
                "pass1_total_median_ms": held_out_retrieval["hybrid"]["latency"][
                    "total_retrieval"
                ]["median_ms"],
                "pass2_total_median_ms": hybrid_pass2["latency"]["total_retrieval"][
                    "median_ms"
                ],
                "pass1_total_p95_ms": held_out_retrieval["hybrid"]["latency"][
                    "total_retrieval"
                ]["p95_ms"],
                "pass2_total_p95_ms": hybrid_pass2["latency"]["total_retrieval"]["p95_ms"],
            },
            "retrieval_dev_hybrid": dev_hybrid,
            "rag_held_out": rag_held_out,
            "rag_all_unanswerable": rag_all_unanswerable,
            "rag_answerability_balanced": rag_answerability_balanced,
        }
        return report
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
                "split",
                "mode",
                "vector_search_mode",
                "answerable_queries",
                "recall_at_5",
                "recall_at_10",
                "mrr",
                "ndcg_at_10",
                "embed_median_ms",
                "dense_db_median_ms",
                "lexical_db_median_ms",
                "total_median_ms",
                "total_p95_ms",
                "failed_queries_count",
            ]
        )
        for key, item in report["retrieval_held_out"].items():
            lat = item["latency"]
            writer.writerow(
                [
                    "held_out",
                    key,
                    item["vector_search_mode"],
                    item["answerable_queries"],
                    item["recall_at_5"],
                    item["recall_at_10"],
                    item["mrr"],
                    item["ndcg_at_10"],
                    lat["query_embedding"]["median_ms"],
                    lat["dense_db"]["median_ms"],
                    lat["lexical_db"]["median_ms"],
                    lat["total_retrieval"]["median_ms"],
                    lat["total_retrieval"]["p95_ms"],
                    item["failed_queries_count"],
                ]
            )
        dev = report["retrieval_dev_hybrid"]
        dlat = dev["latency"]
        writer.writerow(
            [
                "dev",
                "hybrid",
                dev["vector_search_mode"],
                dev["answerable_queries"],
                dev["recall_at_5"],
                dev["recall_at_10"],
                dev["mrr"],
                dev["ndcg_at_10"],
                dlat["query_embedding"]["median_ms"],
                dlat["dense_db"]["median_ms"],
                dlat["lexical_db"]["median_ms"],
                dlat["total_retrieval"]["median_ms"],
                dlat["total_retrieval"]["p95_ms"],
                dev["failed_queries_count"],
            ]
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run RepoLens Phase 3 benchmarks.")
    parser.add_argument(
        "--dataset",
        default=str(REPO_ROOT / "benchmarks" / "eval_dataset.json"),
    )
    parser.add_argument(
        "--output-json",
        default=str(REPO_ROOT / "benchmarks" / "results" / "phase3_retrieval_benchmark.json"),
    )
    parser.add_argument(
        "--output-csv",
        default=str(REPO_ROOT / "benchmarks" / "results" / "phase3_retrieval_benchmark.csv"),
    )
    parser.add_argument(
        "--answerability-dataset",
        default=str(REPO_ROOT / "benchmarks" / "answerability_eval.json"),
    )
    parser.add_argument(
        "--repos-dir",
        default=None,
        help="Optional directory with pinned clones named <repo> or <owner>__<repo>.",
    )
    parser.add_argument(
        "--live-gemini",
        action="store_true",
        help="Explicit opt-in to run against paid live Gemini APIs (requires GEMINI_API_KEY).",
    )
    args = parser.parse_args()
    report = asyncio.run(run_benchmark(args))
    _write_outputs(
        report,
        pathlib.Path(args.output_json),
        pathlib.Path(args.output_csv),
    )
    print(
        json.dumps(
            {
                "embedding_totals": report["embedding_summary"]["totals"],
                "held_out_modes": {
                    k: {
                        "recall@5": v["recall_at_5"],
                        "recall@10": v["recall_at_10"],
                        "mrr": v["mrr"],
                        "ndcg@10": v["ndcg_at_10"],
                        "median_ms": v["latency"]["total_retrieval"]["median_ms"],
                        "p95_ms": v["latency"]["total_retrieval"]["p95_ms"],
                        "failed": v["failed_queries_count"],
                    }
                    for k, v in report["retrieval_held_out"].items()
                },
                "hnsw_vs_exact_top10_overlap": report["hnsw_vs_exact_top10_overlap"],
                "rag_held_out": report["rag_held_out"],
                "rag_answerability_balanced": (
                    {
                        "abstention": report["rag_answerability_balanced"]["abstention"],
                        "per_class_accuracy": report["rag_answerability_balanced"][
                            "per_class_accuracy"
                        ],
                    }
                    if report.get("rag_answerability_balanced")
                    else None
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
