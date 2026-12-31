"""Live Gemini provider end-to-end verification and benchmark runner.

Tests real Google Gemini APIs (`gemini-embedding-001` at 1536d and `gemini-helium`):
1. Model account availability via `client.models.list()`.
2. Live error-handling checks (invalid credentials, unavailable model, 1536d validation).
3. Real public repository indexing (`pallets/itsdangerous`, 200 chunks), Pass 1 live
   embedding + Pass 2 warm-cache deduplication (`0` API calls), HNSW vs exact search,
   hybrid retrieval, and grounded RAG + SSE streaming on a 20-question balanced eval set
   (10 answerable + 10 unanswerable across 5 failure classes).

Outputs sanitized telemetry (never credentials) to
`benchmarks/results/phase3_live_gemini_verification.json`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import pathlib
import sys
import tempfile
from datetime import UTC, datetime
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
for p in (str(REPO_ROOT), str(BACKEND_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from google import genai
from sqlalchemy import text

from benchmarks.run_phase3_benchmark import (
    _embed_snapshot_cold_and_warm,
    _ensure_pinned_checkout,
    _evaluate_retrieval_mode,
    _index_checkout_snapshot,
    _spans_overlap,
    summarize_latencies,
)
from repolens_api.ai.embeddings import GeminiEmbeddingProvider
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import EmbeddingNotReadyError, ProviderError
from repolens_api.db.session import Database
from repolens_api.rag.citations import validate_citations
from repolens_api.rag.generator import GeminiGenerationProvider
from repolens_api.rag.service import RagService
from repolens_api.retrieval.dense import dense_search_chunks
from repolens_api.retrieval.service import HybridRetriever

ITSDANGEROUS_REPO = {
    "name": "pallets/itsdangerous",
    "repo_url": "https://github.com/pallets/itsdangerous",
    "commit_sha": "672971d66a2ef9f85151e53283113f33d642dabd",
    "language": "python",
}

LIVE_EVAL_QUESTIONS: list[dict[str, Any]] = [
    # 10 verified answerable questions across all 6 categories
    {
        "id": "live-its-01",
        "category": "symbol_lookup",
        "should_abstain": False,
        "question": "Where is Signer.derive_key defined and what key_derivation modes does it support?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/signer.py", "start_line": 182, "end_line": 213, "relevance": 2}],
    },
    {
        "id": "live-its-02",
        "category": "implementation_location",
        "should_abstain": False,
        "question": "Where does URLSafeSerializerMixin implement payload compression and base64 encoding?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/url_safe.py", "start_line": 23, "end_line": 70, "relevance": 2}],
    },
    {
        "id": "live-its-03",
        "category": "behavioral_explanation",
        "should_abstain": False,
        "question": "How does Signer.verify_signature check rotated keys in secret_keys?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/signer.py", "start_line": 227, "end_line": 242, "relevance": 2}],
    },
    {
        "id": "live-its-04",
        "category": "error_handling",
        "should_abstain": False,
        "question": "When does Signer.unsign raise BadSignature in src/itsdangerous/signer.py?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/signer.py", "start_line": 244, "end_line": 256, "relevance": 2}],
    },
    {
        "id": "live-its-05",
        "category": "behavioral_explanation",
        "should_abstain": False,
        "question": "How does URLSafeSerializerMixin.load_payload handle a leading dot before base64 decoding?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/url_safe.py", "start_line": 23, "end_line": 53, "relevance": 2}],
    },
    {
        "id": "live-its-06",
        "category": "error_handling",
        "should_abstain": False,
        "question": "What exception attributes does BadTimeSignature record in src/itsdangerous/exc.py?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/exc.py", "start_line": 36, "end_line": 57, "relevance": 2}],
    },
    {
        "id": "live-its-07",
        "category": "configuration_validation",
        "should_abstain": False,
        "question": "How does TimestampSigner.validate verify a signed value with max_age?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/timed.py", "start_line": 160, "end_line": 167, "relevance": 2}],
    },
    {
        "id": "live-its-08",
        "category": "symbol_lookup",
        "should_abstain": False,
        "question": "Where are want_bytes and base64_encode implemented in encoding.py?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/encoding.py", "start_line": 11, "end_line": 25, "relevance": 2}],
    },
    {
        "id": "live-its-09",
        "category": "cross_file_relationship",
        "should_abstain": False,
        "question": "How does URLSafeTimedSerializer combine URLSafeSerializerMixin and TimedSerializer?",
        "ground_truth_spans": [
            {"file_path": "src/itsdangerous/url_safe.py", "start_line": 79, "end_line": 83, "relevance": 2},
            {"file_path": "src/itsdangerous/timed.py", "start_line": 170, "end_line": 228, "relevance": 1},
        ],
    },
    {
        "id": "live-its-10",
        "category": "implementation_location",
        "should_abstain": False,
        "question": "Where is SignatureExpired defined in exc.py and what class does it subclass?",
        "ground_truth_spans": [{"file_path": "src/itsdangerous/exc.py", "start_line": 60, "end_line": 63, "relevance": 2}],
    },
    # 10 unanswerable questions covering all 5 failure classes
    {
        "id": "live-its-u01",
        "category": "unrelated_topic",
        "should_abstain": True,
        "question": "How does this repository configure PostgreSQL pgvector HNSW cosine indexes?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u02",
        "category": "unrelated_topic",
        "should_abstain": True,
        "question": "How does this codebase schedule Celery beat periodic tasks on Kubernetes?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u03",
        "category": "nonexistent_symbol",
        "should_abstain": True,
        "question": "How does Signer.rotateEd25519HardwareKey persist hardware KMS HSM keys?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u04",
        "category": "nonexistent_symbol",
        "should_abstain": True,
        "question": "What parameters does URLSafeSerializer.verifyJwtJwksEndpoint accept?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u05",
        "category": "unsupported_claim",
        "should_abstain": True,
        "question": "How does itsdangerous publish signed events into Apache Kafka partitions?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u06",
        "category": "unsupported_claim",
        "should_abstain": True,
        "question": "How does TimedSerializer distribute revocation lists across a Redis cluster?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u07",
        "category": "ambiguous_question",
        "should_abstain": True,
        "question": "How does it work?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u08",
        "category": "ambiguous_question",
        "should_abstain": True,
        "question": "What happens when it fails?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u09",
        "category": "misleading_premise",
        "should_abstain": True,
        "question": "Why does src/itsdangerous/signer.py use AES-256-GCM symmetric encryption inside derive_key()?",
        "ground_truth_spans": [],
    },
    {
        "id": "live-its-u10",
        "category": "misleading_premise",
        "should_abstain": True,
        "question": "Why does src/itsdangerous/url_safe.py serialize payloads into Protocol Buffers binary wire format?",
        "ground_truth_spans": [],
    },
]


async def _verify_live_error_paths(settings: Settings, api_key: str) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}

    bad_emb = GeminiEmbeddingProvider(
        api_key="AIzaSyInvalidVerificationKey000000",
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        config_version="emb-live-check",
        max_retries=0,
    )
    try:
        await bad_emb.embed_query("check auth")
        outcomes["invalid_embedding_credentials"] = {"passed": False, "error": "unexpected_success"}
    except ProviderError as exc:
        outcomes["invalid_embedding_credentials"] = {
            "passed": True,
            "code": exc.code,
            "status_code": exc.status_code,
            "secret_redacted": "AIzaSyInvalidVerificationKey000000" not in exc.message,
        }

    bad_gen = GeminiGenerationProvider(
        api_key="AIzaSyInvalidVerificationKey000000",
        model_name=settings.gemini_generation_model,
        max_retries=0,
    )
    try:
        await bad_gen.generate(system_instruction="sys", user_prompt="hello")
        outcomes["invalid_generation_credentials"] = {"passed": False, "error": "unexpected_success"}
    except ProviderError as exc:
        outcomes["invalid_generation_credentials"] = {
            "passed": True,
            "code": exc.code,
            "status_code": exc.status_code,
            "secret_redacted": "AIzaSyInvalidVerificationKey000000" not in exc.message,
        }

    unavailable_gen = GeminiGenerationProvider(
        api_key=api_key,
        model_name="gemini-nonexistent-model-check-999",
        max_retries=0,
    )
    try:
        await unavailable_gen.generate(system_instruction="sys", user_prompt="hello")
        outcomes["unavailable_generation_model"] = {"passed": False, "error": "unexpected_success"}
    except ProviderError as exc:
        outcomes["unavailable_generation_model"] = {
            "passed": True,
            "code": exc.code,
            "status_code": exc.status_code,
            "retryable": exc.retryable,
        }

    return outcomes


async def run_live_verification(args: argparse.Namespace) -> dict[str, Any]:
    settings = Settings()
    api_key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else ""
    if not api_key.strip():
        raise SystemExit(
            "GEMINI_API_KEY is not configured. Populate GEMINI_API_KEY in .env before running."
        )

    live_config_version = "emb-live-v1"
    live_settings = settings.model_copy(
        update={
            "embedding_provider": "gemini",
            "embedding_config_version": live_config_version,
            "embedding_model": "gemini-embedding-001",
            "embedding_dimensions": 1536,
            "gemini_generation_model": args.generation_model or settings.gemini_generation_model,
        }
    )

    client = genai.Client(api_key=api_key)
    accessible_models: dict[str, list[str]] = {}
    for m in client.models.list():
        mname = str(getattr(m, "name", ""))
        if any(tok in mname for tok in ("gemini-embedding", "gemini-helium", "gemini-4")):
            accessible_models[mname] = list(getattr(m, "supported_actions", []) or [])

    error_checks = await _verify_live_error_paths(live_settings, api_key)

    # Pace free-tier embedding TPM cleanly (concurrency=1, up to 5 retries honoring retryDelay).
    emb_provider = GeminiEmbeddingProvider(
        api_key=api_key,
        model_name=live_settings.embedding_model,
        dimensions=live_settings.embedding_dimensions,
        config_version=live_config_version,
        max_batch_size=32,
        max_concurrency=1,
        timeout_seconds=30.0,
        max_retries=5,
        backoff_base_seconds=2.0,
    )
    gen_provider = GeminiGenerationProvider(
        api_key=api_key,
        model_name=live_settings.gemini_generation_model,
        timeout_seconds=75.0,
        max_output_tokens=1024,
        temperature=0.1,
        max_retries=2,
        backoff_base_seconds=2.5,
    )

    probe_q = await emb_provider.embed_query("Where is Signer.derive_key defined?", task="search")
    probe_norm = math.sqrt(sum(v * v for v in probe_q.vector))

    db = Database(live_settings.database_url.get_secret_value())
    try:
        repos_dir = pathlib.Path(args.repos_dir) if args.repos_dir else None
        temp_root = pathlib.Path(tempfile.mkdtemp(prefix="repolens_live_gemini_"))
        try:
            checkout_dir = _ensure_pinned_checkout(ITSDANGEROUS_REPO, repos_dir, temp_root)
            indexed = _index_checkout_snapshot(
                db, live_settings, repo_spec=ITSDANGEROUS_REPO, checkout_dir=checkout_dir
            )
            existing_live_emb = None
            with db.session_scope() as session:
                existing_job = (
                    session.execute(
                        text(
                            """
                            SELECT j.snapshot_id, j.total_chunks, j.eligible_chunks, j.embedded_chunks,
                                   j.unique_inputs, j.cache_hits, j.provider_requests, j.total_tokens,
                                   j.estimated_cost_usd,
                                   EXTRACT(EPOCH FROM (j.completed_at - j.started_at)) * 1000.0 AS elapsed_ms
                            FROM embedding_jobs j
                            JOIN snapshots s ON s.id = j.snapshot_id
                            WHERE s.repository_id = :rid
                              AND s.commit_sha = :sha
                              AND j.model_name = :model
                              AND j.dimensions = :dims
                              AND j.config_version = :cfg
                              AND j.status = 'completed'
                              AND j.embedded_chunks = j.total_chunks
                              AND j.provider_requests > 0
                            ORDER BY j.completed_at DESC
                            LIMIT 1
                            """
                        ),
                        {
                            "rid": indexed.repository_id,
                            "sha": ITSDANGEROUS_REPO["commit_sha"],
                            "model": live_settings.embedding_model,
                            "dims": live_settings.embedding_dimensions,
                            "cfg": emb_provider.config_version,
                        },
                    )
                    .mappings()
                    .first()
                )
                if existing_job is not None:
                    existing_live_emb = dict(existing_job)

            if existing_live_emb is not None:
                from repolens_api.db import embedding_store
                from repolens_api.worker.embedding_pipeline import EmbeddingPipeline

                pipeline = EmbeddingPipeline(
                    settings=live_settings, db=db, provider_factory=lambda _s: emb_provider
                )
                with db.session_scope() as session:
                    job2 = embedding_store.create_embedding_job(
                        session,
                        repository_id=indexed.repository_id,
                        snapshot_id=indexed.snapshot_id,
                        model_name=emb_provider.model_name,
                        dimensions=emb_provider.dimensions,
                        config_version=emb_provider.config_version,
                        max_attempts=1,
                    )
                    claimed2 = embedding_store.claim_embedding_job(
                        session, job_id=job2.id, worker_id="live-warm-verifier"
                    )
                    assert claimed2 is not None and claimed2.attempt_token is not None
                import time as _time

                t_warm = _time.perf_counter()
                res2 = await pipeline.execute_claimed_job(
                    claimed2.id, attempt_token=claimed2.attempt_token
                )
                warm_ms = (_time.perf_counter() - t_warm) * 1000.0
                pass1_ms = float(existing_live_emb["elapsed_ms"] or 1.0)
                eligible = int(existing_live_emb["eligible_chunks"])
                emb_metrics = {
                    "repository": indexed.name,
                    "files": indexed.file_count,
                    "total_chunks": int(existing_live_emb["total_chunks"]),
                    "eligible_chunks": eligible,
                    "unique_inputs_pass1": int(existing_live_emb["unique_inputs"]),
                    "cache_hits_pass1": int(existing_live_emb["cache_hits"]),
                    "cache_hit_rate_pass1": round(
                        int(existing_live_emb["cache_hits"]) / eligible, 4
                    ),
                    "provider_requests_pass1": int(existing_live_emb["provider_requests"]),
                    "total_tokens_pass1": int(existing_live_emb["total_tokens"]),
                    "estimated_cost_usd_pass1": round(
                        float(existing_live_emb["estimated_cost_usd"]), 6
                    ),
                    "pass1_elapsed_ms": round(pass1_ms, 2),
                    "pass1_throughput_chunks_per_sec": round(
                        eligible / (pass1_ms / 1000.0), 2
                    ),
                    "cache_hits_pass2_warm": res2.cache_hits,
                    "cache_hit_rate_pass2_warm": round(res2.cache_hits / eligible, 4),
                    "provider_requests_pass2_warm": res2.provider_requests,
                    "pass2_elapsed_ms": round(warm_ms, 2),
                    "time_saved_on_repeat_ms": round(max(0.0, pass1_ms - warm_ms), 2),
                    "embedding_rows": res2.embedded_chunks,
                }
            else:
                emb_metrics = await _embed_snapshot_cold_and_warm(
                    db,
                    live_settings,
                    repo_spec=ITSDANGEROUS_REPO,
                    checkout_dir=checkout_dir,
                    indexed=indexed,
                    provider=emb_provider,
                )
        finally:
            import shutil

            shutil.rmtree(temp_root, ignore_errors=True)

        assert emb_metrics["embedding_rows"] == emb_metrics["total_chunks"], (
            f"Incomplete live embeddings: {emb_metrics['embedding_rows']} != {emb_metrics['total_chunks']}"
        )

        # Verify strict dimension compatibility check on live PostgreSQL pgvector index.
        dim_mismatch_enforced = False
        try:
            with db.session_scope() as session:
                dense_search_chunks(
                    session,
                    repository_id=indexed.repository_id,
                    snapshot_id=indexed.snapshot_id,
                    query_vector=[0.1] * 768,
                    model_name=live_settings.embedding_model,
                    dimensions=768,
                    config_version=emb_provider.config_version,
                    top_k=5,
                )
        except EmbeddingNotReadyError:
            dim_mismatch_enforced = True

        retriever = HybridRetriever(
            settings=live_settings, db=db, embedding_provider=emb_provider
        )
        rag_service = RagService(
            settings=live_settings, retriever=retriever, generator=gen_provider
        )

        repos_map = {"pallets/itsdangerous": indexed}
        answerable_qs = [q for q in LIVE_EVAL_QUESTIONS if not q["should_abstain"]]
        for q in answerable_qs:
            q["repository"] = "pallets/itsdangerous"

        retrieval_modes: dict[str, Any] = {}
        for mode_name, vec_mode in [
            ("lexical", "hnsw"),
            ("dense", "hnsw"),
            ("dense_exact", "exact"),
            ("hybrid", "hnsw"),
        ]:
            m_arg = "dense" if mode_name == "dense_exact" else mode_name
            v_arg = "exact" if vec_mode == "exact" else "hnsw"
            res_mode = await _evaluate_retrieval_mode(
                retriever,
                questions=answerable_qs,
                repos_by_name=repos_map,
                mode=m_arg,  # type: ignore[arg-type]
                vector_search_mode=v_arg,  # type: ignore[arg-type]
                top_k=10,
            )
            retrieval_modes[mode_name] = res_mode

        hnsw_ids = retrieval_modes["dense"].pop("_top10_ids_by_qid")
        exact_ids = retrieval_modes["dense_exact"].pop("_top10_ids_by_qid")
        retrieval_modes["lexical"].pop("_top10_ids_by_qid", None)
        retrieval_modes["hybrid"].pop("_top10_ids_by_qid", None)
        overlaps = [
            len(set(hnsw_ids.get(qid, [])) & set(ex)) / len(ex)
            for qid, ex in exact_ids.items()
            if ex
        ]

        samples: list[dict[str, Any]] = []
        total_gen_tokens = 0
        e2e_ms_list: list[float] = []
        gen_ms_list: list[float] = []
        cite_prec_list: list[float] = []
        cite_rec_list: list[float] = []
        total_cites = 0
        valid_cites = 0
        provider_errors = 0

        for idx_q, q in enumerate(LIVE_EVAL_QUESTIONS):
            if idx_q > 0:
                await asyncio.sleep(3.5)
            print(
                f"[live] {idx_q + 1}/{len(LIVE_EVAL_QUESTIONS)} {q['id']} ({q['category']})",
                file=sys.stderr,
                flush=True,
            )
            try:
                ans = await rag_service.ask(
                    repository_id=indexed.repository_id,
                    owner=indexed.owner,
                    name=indexed.repo_name,
                    canonical_url=indexed.canonical_url,
                    snapshot_id=indexed.snapshot_id,
                    commit_sha=indexed.commit_sha,
                    question=q["question"],
                    mode="hybrid",
                )
            except ProviderError as exc:
                provider_errors += 1
                samples.append(
                    {
                        "id": q["id"],
                        "category": q["category"],
                        "should_abstain": q["should_abstain"],
                        "question": q["question"],
                        "provider_error": {"code": exc.code, "message": exc.message},
                    }
                )
                continue

            e2e_ms_list.append(ans.total_ms)
            gen_ms_list.append(ans.generation_ms)
            total_gen_tokens += ans.usage.total_tokens

            vcheck = validate_citations(
                ans.answer,
                context=ans.context,
                repository_id=indexed.repository_id,
                snapshot_id=indexed.snapshot_id,
                commit_sha=indexed.commit_sha,
            )
            total_cites += len(ans.citations)
            valid_cites += len(vcheck.citations)

            gt_spans = q.get("ground_truth_spans", [])
            if (not q["should_abstain"]) and gt_spans:
                if ans.citations:
                    mc = sum(
                        1
                        for c in ans.citations
                        if any(
                            _spans_overlap(c.file_path, c.start_line, c.end_line, g)
                            for g in gt_spans
                        )
                    )
                    cite_prec_list.append(mc / len(ans.citations))
                else:
                    cite_prec_list.append(0.0)
                ms = sum(
                    1
                    for g in gt_spans
                    if any(
                        _spans_overlap(c.file_path, c.start_line, c.end_line, g)
                        for c in ans.citations
                    )
                )
                cite_rec_list.append(ms / len(gt_spans))

            samples.append(
                {
                    "id": q["id"],
                    "category": q["category"],
                    "should_abstain": q["should_abstain"],
                    "question": q["question"],
                    "insufficient_evidence": ans.insufficient_evidence,
                    "grounding_status": ans.grounding_status,
                    "repair_applied": ans.repair_applied,
                    "answer": ans.answer,
                    "citations": [
                        {
                            "evidence_id": c.evidence_id,
                            "file_path": c.file_path,
                            "start_line": c.start_line,
                            "end_line": c.end_line,
                            "qualified_name": c.qualified_name,
                            "github_url": c.github_url,
                        }
                        for c in ans.citations
                    ],
                    "ground_truth_spans": gt_spans,
                    "usage": {
                        "input_tokens": ans.usage.input_tokens,
                        "output_tokens": ans.usage.output_tokens,
                        "total_tokens": ans.usage.total_tokens,
                        "reported_by_provider": ans.usage.reported_by_provider,
                    },
                    "latency_ms": {"generation": ans.generation_ms, "total": ans.total_ms},
                }
            )

        # Live SSE verification on 4 representative queries (2 answerable + 2 unanswerable).
        stream_checks: list[dict[str, Any]] = []
        for sq in [
            LIVE_EVAL_QUESTIONS[0],
            LIVE_EVAL_QUESTIONS[2],
            LIVE_EVAL_QUESTIONS[10],
            LIVE_EVAL_QUESTIONS[12],
        ]:
            await asyncio.sleep(5.0)
            try:
                evs = [
                    ev
                    async for ev in rag_service.ask_stream(
                        repository_id=indexed.repository_id,
                        owner=indexed.owner,
                        name=indexed.repo_name,
                        canonical_url=indexed.canonical_url,
                        snapshot_id=indexed.snapshot_id,
                        commit_sha=indexed.commit_sha,
                        question=sq["question"],
                        mode="hybrid",
                    )
                ]
                ev_types = [e.event_type for e in evs]
                done_ev = next((e for e in evs if e.event_type == "done"), None)
                stream_checks.append(
                    {
                        "id": sq["id"],
                        "events_count": len(evs),
                        "starts_with_retrieval": ev_types[0] == "retrieval" if ev_types else False,
                        "ends_with_citations_done": ev_types[-2:] == ["citations", "done"],
                        "grounding_status": (
                            done_ev.payload["grounding_status"] if done_ev else None
                        ),
                        "insufficient_evidence": (
                            done_ev.payload["insufficient_evidence"] if done_ev else None
                        ),
                    }
                )
            except ProviderError as exc:
                stream_checks.append(
                    {
                        "id": sq["id"],
                        "error_code": exc.code,
                        "error_message": exc.message,
                    }
                )

        completed_samples = [r for r in samples if "provider_error" not in r]
        tp = sum(
            1 for r in completed_samples if r["should_abstain"] and r["insufficient_evidence"]
        )
        fn = sum(
            1
            for r in completed_samples
            if r["should_abstain"] and not r["insufficient_evidence"]
        )
        fp = sum(
            1
            for r in completed_samples
            if not r["should_abstain"] and r["insufficient_evidence"]
        )
        tn = sum(
            1
            for r in completed_samples
            if not r["should_abstain"] and not r["insufficient_evidence"]
        )
        n_pos = tp + fn
        n_neg = tn + fp
        ans_acc = round(tn / n_neg, 4) if n_neg else None
        abs_rec = round(tp / n_pos, 4) if n_pos else None
        abs_prec = round(tp / (tp + fp), 4) if (tp + fp) else 0.0
        bal_acc = (
            round(0.5 * ((tn / n_neg) + (tp / n_pos)), 4) if (n_pos > 0 and n_neg > 0) else None
        )

        return {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "is_live_gemini": True,
            "repository": ITSDANGEROUS_REPO,
            "embedding_model": live_settings.embedding_model,
            "embedding_dimensions": live_settings.embedding_dimensions,
            "embedding_config_version": live_config_version,
            "generation_model": live_settings.gemini_generation_model,
            "accessible_account_models": accessible_models,
            "probe_query_vector_dims": len(probe_q.vector),
            "probe_query_vector_l2_norm": round(probe_norm, 6),
            "probe_query_tokens_reported": probe_q.tokens_reported_by_provider,
            "dimension_mismatch_rejected": dim_mismatch_enforced,
            "error_handling_verification": error_checks,
            "embedding_benchmark_live": emb_metrics,
            "retrieval_live_10q": retrieval_modes,
            "hnsw_vs_exact_top10_overlap": round(sum(overlaps) / len(overlaps), 4)
            if overlaps
            else 0.0,
            "rag_live_summary": {
                "total_queries": len(samples),
                "completed_queries": len(completed_samples),
                "provider_errors": provider_errors,
                "total_generation_tokens": total_gen_tokens,
                "structural_citation_validity_rate": (
                    round(valid_cites / total_cites, 4) if total_cites else 1.0
                ),
                "citation_precision_vs_ground_truth": (
                    round(sum(cite_prec_list) / len(cite_prec_list), 4) if cite_prec_list else 0.0
                ),
                "citation_recall_vs_ground_truth": (
                    round(sum(cite_rec_list) / len(cite_rec_list), 4) if cite_rec_list else 0.0
                ),
                "answerability_balanced_20q": {
                    "positive_class": "unanswerable (should_abstain=True)",
                    "predicted_positive": "abstained (insufficient_evidence=True)",
                    "answerable_accuracy": ans_acc,
                    "abstention_recall": abs_rec,
                    "abstention_precision": abs_prec,
                    "balanced_accuracy": bal_acc,
                    "confusion_matrix": {
                        "positive_class": "unanswerable (should_abstain=True)",
                        "predicted_positive": "abstained (insufficient_evidence=True)",
                        "tp_unanswerable_abstained": tp,
                        "fn_unanswerable_answered": fn,
                        "fp_answerable_abstained": fp,
                        "tn_answerable_answered": tn,
                        "tp": tp,
                        "fn": fn,
                        "fp": fp,
                        "tn": tn,
                    },
                },
                "latency": {
                    "generation": summarize_latencies(gen_ms_list),
                    "end_to_end": summarize_latencies(e2e_ms_list),
                },
            },
            "sse_stream_verification": stream_checks,
            "samples": samples,
        }
    finally:
        db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run live Gemini verification suite.")
    parser.add_argument(
        "--repos-dir",
        default=None,
        help="Optional directory with pinned clones.",
    )
    parser.add_argument(
        "--generation-model",
        default=None,
        help="Optional Gemini generation model override (e.g. gemini-3.5-flash-lite).",
    )
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "benchmarks" / "results" / "phase3_live_gemini_verification.json"),
    )
    args = parser.parse_args()
    report = asyncio.run(run_live_verification(args))
    out_path = pathlib.Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "repository": report["repository"]["name"],
                "accessible_models_count": len(report["accessible_account_models"]),
                "error_checks": report["error_handling_verification"],
                "probe_vector_dims": report["probe_query_vector_dims"],
                "probe_l2_norm": report["probe_query_vector_l2_norm"],
                "dimension_mismatch_rejected": report["dimension_mismatch_rejected"],
                "embedding_benchmark_live": report["embedding_benchmark_live"],
                "retrieval_live_10q": {
                    k: {
                        "R@5": v["recall_at_5"],
                        "R@10": v["recall_at_10"],
                        "MRR": v["mrr"],
                        "nDCG@10": v["ndcg_at_10"],
                        "median_ms": v["latency"]["total_retrieval"]["median_ms"],
                        "p95_ms": v["latency"]["total_retrieval"]["p95_ms"],
                    }
                    for k, v in report["retrieval_live_10q"].items()
                },
                "rag_live_summary": report["rag_live_summary"],
                "sse_stream_verification": report["sse_stream_verification"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
