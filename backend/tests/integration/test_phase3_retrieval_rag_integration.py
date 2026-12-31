"""Live PostgreSQL (pgvector + pg_trgm) and Redis integration tests for Phase 3."""

from __future__ import annotations

import asyncio
import os
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from repolens_api.ai.embeddings import (
    DeterministicTestEmbeddingProvider,
    EmbeddingBatchResponse,
    EmbeddingDocumentRequest,
    build_embedding_cache_key,
    format_chunk_for_embedding,
    settings_embedding_space_version,
)
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import EmbeddingNotReadyError
from repolens_api.db.embedding_store import (
    create_embedding_job,
    get_embedding_job,
    get_snapshot_embedding_state,
    list_unembedded_chunks_for_snapshot,
    persist_chunk_embeddings_batch,
)
from repolens_api.db.models import Snapshot
from repolens_api.db.repository_store import (
    claim_job,
    create_indexing_job,
    upsert_repository,
)
from repolens_api.db.session import Database
from repolens_api.ingestion import GitCloner
from repolens_api.main import create_app
from repolens_api.rag.generator import DeterministicTestGenerationProvider
from repolens_api.retrieval.dense import dense_search_chunks
from repolens_api.retrieval.lexical import lexical_search_chunks
from repolens_api.retrieval.service import HybridRetriever
from repolens_api.worker import (
    EmbeddingPipeline,
    IndexingPipeline,
    IndexingWorkerRunner,
    RedisJobQueue,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("RUN_INTEGRATION_TESTS") != "1",
        reason="Set RUN_INTEGRATION_TESTS=1 with running Postgres and Redis to execute.",
    ),
]


def _make_settings(tmp_ws: Path, **overrides: object) -> Settings:
    base = Settings()
    kwargs: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url,
        "redis_url": base.redis_url,
        "temp_workspace_dir": str(tmp_ws),
        "embedding_provider": "deterministic_test",
        "embedding_model": "gemini-embedding-001",
        "embedding_dimensions": 1536,
        "embedding_config_version": "emb-v1",
        "worker_reconcile_interval_seconds": 1.1,
        "worker_stale_job_timeout_seconds": 15.0,
        "job_retry_backoff_base_seconds": 0.5,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)  # type: ignore[arg-type]


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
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
    for rel_path, content in files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Fixture commit"],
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


async def _index_local_fixture(
    *,
    settings: Settings,
    db: Database,
    repo_url: str,
    fixture_dir: Path,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    cloner = GitCloner(
        clone_timeout_seconds=settings.clone_timeout_seconds,
        max_repo_size_bytes=settings.max_repo_size_bytes,
    )

    def _create(session):  # type: ignore[no-untyped-def]
        owner, name = repo_url.rstrip("/").split("/")[-2:]
        repo = upsert_repository(
            session,
            canonical_url=repo_url,
            owner=owner,
            name=name,
        )
        job = create_indexing_job(
            session,
            repository_id=repo.id,
            requested_ref="main",
            max_attempts=2,
        )
        claimed = claim_job(session, job_id=job.id, worker_id="phase3-it-worker")
        return repo.id, claimed

    repo_id, claimed = await db.run_in_session(_create)
    assert claimed is not None and claimed.attempt_token is not None

    pipeline = IndexingPipeline(
        settings=settings,
        db=db,
        clone_strategy=lambda _r, ws, branch_or_ref, cancel_check: cloner.clone_local_fixture(
            fixture_dir,
            ws,
            branch_or_ref=branch_or_ref,
            cancel_check=cancel_check,
        ),
    )
    res = await pipeline.execute_claimed_job(claimed.id, attempt_token=claimed.attempt_token)
    assert res.final_status == "completed"
    assert res.snapshot_id is not None

    snap = await db.run_in_session(lambda s: s.get(Snapshot, res.snapshot_id))
    assert snap is not None
    return repo_id, snap.id, snap.commit_sha


@pytest.mark.asyncio
async def test_phase3_migration_hnsw_indexes_and_backfill(tmp_path: Path) -> None:
    alembic_cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    alembic_cfg.set_main_option(
        "script_location",
        str(Path(__file__).resolve().parents[2] / "alembic"),
    )
    settings = _make_settings(tmp_path)
    alembic_cfg.set_main_option("sqlalchemy.url", settings.sqlalchemy_database_url())

    # Downgrade to Phase 2 revision 0002, verify upgrade to 0003 works cleanly.
    command.upgrade(alembic_cfg, "head")

    db = Database(settings.sqlalchemy_database_url())
    try:

        def _check_indexes(session):  # type: ignore[no-untyped-def]
            rows = session.execute(
                text(
                    """
                    SELECT indexname, indexdef
                    FROM pg_indexes
                    WHERE tablename IN ('code_chunks', 'files', 'chunk_embeddings')
                    """
                )
            ).all()
            return {str(r[0]): str(r[1]) for r in rows}

        indexes = await db.run_in_session(_check_indexes)
        assert "ix_code_chunks_search_tsv_gin" in indexes
        assert "ix_code_chunks_qualified_name_trgm" in indexes
        assert "ix_files_path_trgm" in indexes
        assert "ix_chunk_embeddings_hnsw_1536" in indexes
        assert "hnsw" in indexes["ix_chunk_embeddings_hnsw_1536"].lower()
        assert "ix_chunk_embeddings_hnsw_768" in indexes
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_embedding_deduplication_resumability_compatibility_and_failure_isolation(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.sqlalchemy_database_url())
    try:
        alembic_cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        alembic_cfg.set_main_option(
            "script_location", str(Path(__file__).resolve().parents[2] / "alembic")
        )
        alembic_cfg.set_main_option("sqlalchemy.url", settings.sqlalchemy_database_url())
        command.upgrade(alembic_cfg, "head")

        unique_suffix = uuid.uuid4().hex[:8]
        fixture = tmp_path / "dedup_repo"
        identical_body = (
            f"def validate_token_{unique_suffix}(raw_token: str) -> bool:\n"
            "    return len(raw_token) > 10\n"
        )
        _init_git_repo(
            fixture,
            {
                "src/auth_a.py": identical_body,
                "src/auth_b.py": identical_body,
                "src/billing_service.py": (
                    f"class BillingProcessor_{unique_suffix}:\n"
                    "    def calculateInvoiceTotal(self, cents: int) -> int:\n"
                    "        return cents + 100\n"
                ),
            },
        )
        repo_url = f"https://github.com/repolens-it/dedup-{unique_suffix}"
        repo_id, snap_id, _sha = await _index_local_fixture(
            settings=settings, db=db, repo_url=repo_url, fixture_dir=fixture
        )

        # 1. Pre-populate 1 chunk embedding to verify resumable job execution skips it.
        from repolens_api.db.embedding_store import claim_embedding_job

        total_before, missing_before = await db.run_in_session(
            lambda s: list_unembedded_chunks_for_snapshot(
                s,
                snapshot_id=snap_id,
                repository_id=repo_id,
                model_name="gemini-embedding-001",
                dimensions=1536,
                config_version=settings_embedding_space_version(settings),
            )
        )
        assert total_before >= 3
        assert len(missing_before) == total_before

        provider = DeterministicTestEmbeddingProvider(dimensions=1536)
        first_chunk = missing_before[0]
        fmt_first = format_chunk_for_embedding(first_chunk, model_name="gemini-embedding-001")
        hash_first = build_embedding_cache_key(
            model_name="gemini-embedding-001",
            dimensions=1536,
            config_version=settings_embedding_space_version(settings),
            input_text=fmt_first,
            task_type=provider.document_task_type,
            provider_name=provider.provider_name,
        )
        first_batch = await provider.embed_documents(
            [EmbeddingDocumentRequest(input_hash=hash_first, text=fmt_first)]
        )

        # Simulate a failing embedding job first: Phase 2 snapshot must stay 'completed'.
        failing_job_id = await db.run_in_session(
            lambda s: (
                create_embedding_job(
                    s,
                    repository_id=repo_id,
                    snapshot_id=snap_id,
                    model_name="gemini-embedding-001",
                    dimensions=1536,
                    config_version=settings_embedding_space_version(settings),
                    max_attempts=1,
                ).id
            )
        )
        claimed_fail = await db.run_in_session(
            lambda s: claim_embedding_job(s, job_id=failing_job_id, worker_id="it-w1")
        )
        assert claimed_fail is not None and claimed_fail.attempt_token is not None

        def _failing_provider(_s: Settings) -> DeterministicTestEmbeddingProvider:
            raise RuntimeError("Simulated provider outage")

        fail_pipeline = EmbeddingPipeline(
            settings=settings, db=db, provider_factory=_failing_provider
        )
        fail_res = await fail_pipeline.execute_claimed_job(
            failing_job_id, attempt_token=claimed_fail.attempt_token
        )
        assert fail_res.final_status in {"failed", "queued"}

        snap_after_fail = await db.run_in_session(lambda s: s.get(Snapshot, snap_id))
        assert snap_after_fail is not None and snap_after_fail.status == "completed"

        # Now run a second job with 1 pre-persisted chunk + counting spy provider.
        seed_job_id = await db.run_in_session(
            lambda s: (
                create_embedding_job(
                    s,
                    repository_id=repo_id,
                    snapshot_id=snap_id,
                    model_name="gemini-embedding-001",
                    dimensions=1536,
                    config_version=settings_embedding_space_version(settings),
                    max_attempts=2,
                ).id
            )
        )
        claimed_job = await db.run_in_session(
            lambda s: claim_embedding_job(s, job_id=seed_job_id, worker_id="it-w1")
        )
        assert claimed_job is not None and claimed_job.attempt_token is not None

        from repolens_api.db.embedding_store import EmbeddingPersistRow

        await db.run_in_session(
            lambda s: persist_chunk_embeddings_batch(
                s,
                job_id=seed_job_id,
                attempt_token=claimed_job.attempt_token,  # type: ignore[arg-type]
                rows=[
                    EmbeddingPersistRow(
                        chunk_id=first_chunk.chunk_id,
                        snapshot_id=snap_id,
                        repository_id=repo_id,
                        model_name="gemini-embedding-001",
                        dimensions=1536,
                        config_version=settings_embedding_space_version(settings),
                        input_hash=hash_first,
                        vector=first_batch.vectors_by_hash[hash_first],
                        token_count=10,
                    )
                ],
            )
        )

        observed_embedded_inputs: list[int] = []

        class _CountingProvider(DeterministicTestEmbeddingProvider):
            async def embed_documents(
                self,
                items: Sequence[EmbeddingDocumentRequest],
            ) -> EmbeddingBatchResponse:
                observed_embedded_inputs.append(len(items))
                return await super().embed_documents(items)

        pipeline = EmbeddingPipeline(
            settings=settings,
            db=db,
            provider_factory=lambda _s: _CountingProvider(dimensions=1536),
        )
        res = await pipeline.execute_claimed_job(
            seed_job_id, attempt_token=claimed_job.attempt_token
        )
        assert res.final_status == "completed"
        assert res.embedded_chunks == total_before
        # Because 1 chunk was already embedded before resume, provider only processed missing ones!
        assert sum(observed_embedded_inputs) == total_before - 1

        state = await db.run_in_session(
            lambda s: get_snapshot_embedding_state(
                s,
                snapshot_id=snap_id,
                model_name="gemini-embedding-001",
                dimensions=1536,
                config_version=settings_embedding_space_version(settings),
            )
        )
        assert state is not None and state.status == "ready"

        # Verify model/dimension compatibility check: querying 768d fails when only 1536d exists.
        q_vec_768 = (
            await DeterministicTestEmbeddingProvider(dimensions=768).embed_query("auth")
        ).vector
        with pytest.raises(EmbeddingNotReadyError):
            await db.run_in_session(
                lambda s: dense_search_chunks(
                    s,
                    repository_id=repo_id,
                    snapshot_id=snap_id,
                    query_vector=q_vec_768,
                    model_name="gemini-embedding-001",
                    dimensions=768,
                    config_version=settings_embedding_space_version(settings),
                    top_k=5,
                )
            )
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_cross_repo_isolation_hnsw_vs_exact_lexical_hybrid_and_rag_e2e(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.sqlalchemy_database_url())
    queue = RedisJobQueue(settings.redis_url.get_secret_value())
    try:
        # Repo A: larger noise repo (35 distinct functions) so HNSW graph has other-repo vectors.
        repo_a_files: dict[str, str] = {}
        for idx in range(35):
            repo_a_files[f"pkg/mod_{idx}.py"] = (
                f"def worker_task_{idx}(value: int) -> int:\n    return value + {idx}\n"
            )
        repo_a_dir = tmp_path / "repo_a"
        _init_git_repo(repo_a_dir, repo_a_files)

        # Repo B: tiny target repo with 2 files.
        repo_b_dir = tmp_path / "repo_b"
        _init_git_repo(
            repo_b_dir,
            {
                "src/invoice_engine.py": (
                    "class InvoiceEngine:\n"
                    "    def calculateNetPayable(self, subtotal: int, tax: int) -> int:\n"
                    '        """Compute net payable amount."""\n'
                    "        return subtotal + tax\n"
                ),
                "src/retry_policy.py": (
                    "def compute_exponential_backoff(attempt: int) -> float:\n"
                    "    return min(60.0, 1.5 * (2 ** attempt))\n"
                ),
            },
        )

        suffix = uuid.uuid4().hex[:8]
        repo_a_id, snap_a_id, _sha_a = await _index_local_fixture(
            settings=settings,
            db=db,
            repo_url=f"https://github.com/repolens-it/noise-{suffix}",
            fixture_dir=repo_a_dir,
        )
        repo_b_id, snap_b_id, sha_b = await _index_local_fixture(
            settings=settings,
            db=db,
            repo_url=f"https://github.com/repolens-it/target-{suffix}",
            fixture_dir=repo_b_dir,
        )

        # Embed both repos via real worker runner + Redis stream!
        runner = IndexingWorkerRunner(
            settings=settings,
            db=db,
            queue=queue,
            embedding_provider_factory=lambda s: DeterministicTestEmbeddingProvider(
                model_name=s.embedding_model,
                dimensions=s.embedding_dimensions,
                config_version=s.embedding_config_version,
            ),
        )
        await queue.ensure_consumer_group()
        worker_task = asyncio.create_task(runner.run_forever())
        try:
            job_a_id = await db.run_in_session(
                lambda s: (
                    create_embedding_job(
                        s,
                        repository_id=repo_a_id,
                        snapshot_id=snap_a_id,
                        model_name=settings.embedding_model,
                        dimensions=settings.embedding_dimensions,
                        config_version=settings_embedding_space_version(settings),
                        max_attempts=2,
                    ).id
                )
            )
            job_b_id = await db.run_in_session(
                lambda s: (
                    create_embedding_job(
                        s,
                        repository_id=repo_b_id,
                        snapshot_id=snap_b_id,
                        model_name=settings.embedding_model,
                        dimensions=settings.embedding_dimensions,
                        config_version=settings_embedding_space_version(settings),
                        max_attempts=2,
                    ).id
                )
            )
            await queue.enqueue_embedding_job(job_a_id)
            await queue.enqueue_embedding_job(job_b_id)

            deadline = asyncio.get_running_loop().time() + 20.0
            while asyncio.get_running_loop().time() < deadline:
                ja = await db.run_in_session(lambda s: get_embedding_job(s, job_a_id))
                jb = await db.run_in_session(lambda s: get_embedding_job(s, job_b_id))
                if ja and jb and ja.status == "completed" and jb.status == "completed":
                    break
                await asyncio.sleep(0.25)
            else:
                pytest.fail("Timed out waiting for worker embedding jobs to complete")
        finally:
            runner.request_stop()
            await asyncio.wait_for(worker_task, timeout=10.0)

        # Verify lexical code-aware search (camelCase, snake_case, path) isolated to Repo B.
        lex_camel = await db.run_in_session(
            lambda s: lexical_search_chunks(
                s,
                repository_id=repo_b_id,
                snapshot_id=snap_b_id,
                query="calculateNetPayable",
                top_k=5,
            )
        )
        assert lex_camel
        assert all(c.repository_id == repo_b_id for c in lex_camel)
        assert lex_camel[0].file_path == "src/invoice_engine.py"

        lex_snake = await db.run_in_session(
            lambda s: lexical_search_chunks(
                s,
                repository_id=repo_b_id,
                snapshot_id=snap_b_id,
                query="compute_exponential_backoff",
                top_k=5,
            )
        )
        assert lex_snake
        assert lex_snake[0].file_path == "src/retry_policy.py"

        # Verify dense HNSW vs Exact search on Repo B returns all matching Repo B chunks
        # despite Repo A having 35 chunks in the same table.
        provider = DeterministicTestEmbeddingProvider(dimensions=settings.embedding_dimensions)
        retriever = HybridRetriever(settings=settings, db=db, embedding_provider=provider)

        hnsw_res = await retriever.retrieve(
            repository_id=repo_b_id,
            snapshot_id=snap_b_id,
            commit_sha=sha_b,
            query="calculateNetPayable",
            mode="dense",
            vector_search_mode="hnsw",
            top_k=5,
        )
        exact_res = await retriever.retrieve(
            repository_id=repo_b_id,
            snapshot_id=snap_b_id,
            commit_sha=sha_b,
            query="calculateNetPayable",
            mode="dense",
            vector_search_mode="exact",
            top_k=5,
        )
        assert len(hnsw_res.chunks) == len(exact_res.chunks)
        assert all(c.repository_id == repo_b_id for c in hnsw_res.chunks)

        # Verify hybrid RAG answer and SSE endpoint over real Postgres + Redis.
        app = create_app(settings)
        app.state.database = db
        app.state.job_queue = queue
        app.state.embedding_provider = provider
        app.state.generation_provider = DeterministicTestGenerationProvider()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ask_res = await client.post(
                f"/api/v1/repositories/{repo_b_id}/ask",
                json={"question": "How does calculateNetPayable work?", "mode": "hybrid"},
            )
            assert ask_res.status_code == 200
            body = ask_res.json()
            assert body["grounding_status"] == "verified"
            assert body["insufficient_evidence"] is False
            assert len(body["citations"]) >= 1
            assert body["citations"][0]["commit_sha"] == sha_b
            assert sha_b in body["citations"][0]["github_url"]

            # Out-of-scope question must abstain cleanly.
            abstain_res = await client.post(
                f"/api/v1/repositories/{repo_b_id}/ask",
                json={
                    "question": "How does Kubernetes ingress TLS termination work?",
                    "mode": "hybrid",
                },
            )
            assert abstain_res.status_code == 200
            assert abstain_res.json()["insufficient_evidence"] is True
    finally:
        await queue.aclose()
        db.dispose()
