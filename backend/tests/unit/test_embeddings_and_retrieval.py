"""Unit tests for embedding cache, Gemini provider retries, lexical normalization, and RRF."""

from __future__ import annotations

import math
import random
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import errors as genai_errors

from repolens_api.ai.embeddings import (
    DeterministicTestEmbeddingProvider,
    EmbeddingDocumentRequest,
    GeminiEmbeddingProvider,
    build_embedding_cache_key,
    build_embedding_provider,
    embedding_request_reserver,
    embedding_space_version,
    format_chunk_for_embedding,
    format_query_for_embedding,
    l2_normalize,
    settings_embedding_space_version,
    validate_embedding_config,
)
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import BudgetExceededError, ProviderError, ValidationError
from repolens_api.db.embedding_store import ChunkForEmbedding
from repolens_api.retrieval.fusion import (
    build_github_permalink,
    build_grounded_context,
    reciprocal_rank_fusion,
)
from repolens_api.retrieval.lexical import normalize_code_query
from repolens_api.retrieval.models import RetrievedChunk


def _sample_chunk(
    *,
    file_path: str = "src/worker/runner.py",
    qualified_name: str | None = "IndexingWorkerRunner.run_forever",
    start_line: int = 10,
    end_line: int = 25,
    source_text: str = "def run_forever(self):\n    return True\n",
    dense_rank: int | None = None,
    dense_score: float | None = None,
    lexical_rank: int | None = None,
    lexical_score: float | None = None,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        chunk_uid=f"{file_path}:{start_line}-{end_line}",
        file_path=file_path,
        language="python",
        chunk_type="method",
        qualified_name=qualified_name,
        start_line=start_line,
        end_line=end_line,
        start_byte=0,
        end_byte=len(source_text.encode("utf-8")),
        source_text=source_text,
        content_sha256="abc123",
        char_count=len(source_text),
        dense_rank=dense_rank,
        dense_score=dense_score,
        lexical_rank=lexical_rank,
        lexical_score=lexical_score,
    )


def test_embedding_cache_identity_changes_on_model_dim_config_or_input() -> None:
    base = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def foo(): pass",
    )
    same = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def foo(): pass",
    )
    diff_model = build_embedding_cache_key(
        model_name="gemini-embedding-2",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def foo(): pass",
    )
    diff_dim = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=768,
        config_version="emb-v1",
        input_text="def foo(): pass",
    )
    diff_cfg = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v2",
        input_text="def foo(): pass",
    )
    diff_input = build_embedding_cache_key(
        model_name="gemini-embedding-001",
        dimensions=1536,
        config_version="emb-v1",
        input_text="def bar(): pass",
    )

    assert base == same
    assert len({base, diff_model, diff_dim, diff_cfg, diff_input}) == 5


def test_embedding_model_and_dimension_validation() -> None:
    spec = validate_embedding_config("gemini-embedding-001", 1536)
    assert spec.input_token_limit == 2048

    spec2 = validate_embedding_config("gemini-embedding-2", 768)
    assert spec2.input_token_limit == 8192

    with pytest.raises(ValidationError, match="Unsupported embedding model"):
        validate_embedding_config("text-embedding-004", 768)

    with pytest.raises(ValidationError, match="outside supported range"):
        validate_embedding_config("gemini-embedding-001", 64)

    with pytest.raises(ValidationError, match="outside supported range"):
        validate_embedding_config("gemini-embedding-001", 4096)


def test_l2_normalize_and_build_provider_fail_closed_without_key() -> None:
    normed = l2_normalize([3.0, 4.0])
    assert math.isclose(normed[0], 0.6, rel_tol=1e-6)
    assert math.isclose(normed[1], 0.8, rel_tol=1e-6)

    with pytest.raises(ProviderError, match="zero-norm"):
        l2_normalize([0.0, 0.0])

    settings = Settings(_env_file=None, embedding_provider="gemini", gemini_api_key=None)
    with pytest.raises(ProviderError, match="GEMINI_API_KEY"):
        build_embedding_provider(settings)


def test_format_chunk_and_query_for_both_gemini_models() -> None:
    chunk = ChunkForEmbedding(
        chunk_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        file_path="src/app.py",
        language="python",
        chunk_type="function",
        qualified_name="startServer",
        start_line=1,
        end_line=5,
        source_text="def startServer(): pass",
    )
    txt1 = format_chunk_for_embedding(chunk, model_name="gemini-embedding-001")
    txt2 = format_chunk_for_embedding(chunk, model_name="gemini-embedding-2")
    assert "src/app.py" in txt1
    assert txt2.startswith("title: src/app.py :: startServer | text:")

    assert format_query_for_embedding("my query", model_name="gemini-embedding-001") == "my query"
    assert (
        format_query_for_embedding("my query", model_name="gemini-embedding-2", task="search")
        == "task: code retrieval | query: my query"
    )
    assert (
        format_query_for_embedding("my query", model_name="gemini-embedding-2", task="qa")
        == "task: question answering | query: my query"
    )


@pytest.mark.asyncio
async def test_gemini_embedding_provider_retries_rate_limit_and_sanitizes_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = AsyncMock()
    monkeypatch.setattr("repolens_api.ai.embeddings.asyncio.sleep", sleep_mock)

    fake_secret = "AIzaSySecretTestKeyForRedaction99999"
    api_err = genai_errors.APIError(
        code=429,
        response_json={
            "error": {
                "message": f"Rate limited with key {fake_secret}",
                "status": "RESOURCE_EXHAUSTED",
            }
        },
    )
    ok_response = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[3.0, 4.0] + [0.0] * 126)],
        usage_metadata=SimpleNamespace(total_token_count=12),
    )

    mock_embed = AsyncMock(side_effect=[api_err, ok_response])
    fake_client = MagicMock()
    fake_client.aio.models.embed_content = mock_embed

    provider = GeminiEmbeddingProvider(
        api_key=fake_secret,
        model_name="gemini-embedding-001",
        dimensions=128,
        max_retries=2,
        backoff_base_seconds=0.1,
        rng=random.Random(0),
        client_factory=lambda _k, _t: fake_client,
    )

    res = await provider.embed_documents(
        [EmbeddingDocumentRequest(input_hash="h1", text="def run(): pass")]
    )
    assert "h1" in res.vectors_by_hash
    assert len(res.vectors_by_hash["h1"]) == 128
    assert math.isclose(sum(v * v for v in res.vectors_by_hash["h1"]), 1.0, rel_tol=1e-5)
    assert res.total_tokens == 12
    assert res.tokens_reported_by_provider is True
    assert sleep_mock.await_count == 1

    # Verify secret is stripped if retries exhaust.
    mock_embed_fail = AsyncMock(side_effect=api_err)
    fake_client.aio.models.embed_content = mock_embed_fail
    with pytest.raises(ProviderError) as exc_info:
        await provider.embed_query("hello")
    assert fake_secret not in exc_info.value.message
    assert "[REDACTED" in exc_info.value.message


@pytest.mark.asyncio
async def test_gemini_embedding_provider_rejects_dimension_mismatch_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("repolens_api.ai.embeddings.asyncio.sleep", AsyncMock())

    bad_dim_response = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[1.0, 2.0, 3.0])],
        usage_metadata=None,
    )
    fake_client = MagicMock()
    fake_client.aio.models.embed_content = AsyncMock(return_value=bad_dim_response)

    provider = GeminiEmbeddingProvider(
        api_key="test-key",
        model_name="gemini-embedding-001",
        dimensions=128,
        max_retries=0,
        client_factory=lambda _k, _t: fake_client,
    )
    with pytest.raises(ProviderError, match="dimension mismatch"):
        await provider.embed_query("check")

    fake_client.aio.models.embed_content = AsyncMock(side_effect=TimeoutError("timed out"))
    with pytest.raises(ProviderError, match="timed out"):
        await provider.embed_query("check")


@pytest.mark.asyncio
async def test_gemini_embedding_provider_rejects_auth_unavailable_model_and_malformed() -> None:
    secret = "AIzaSyVerySecretCredential123456"
    fake_client = MagicMock()
    provider = GeminiEmbeddingProvider(
        api_key=secret,
        model_name="gemini-embedding-001",
        dimensions=128,
        max_retries=2,
        client_factory=lambda _k, _t: fake_client,
    )

    auth_err = genai_errors.APIError(
        code=401,
        response_json={
            "error": {"message": f"API key {secret} invalid", "status": "UNAUTHENTICATED"}
        },
    )
    fake_client.aio.models.embed_content = AsyncMock(side_effect=auth_err)
    with pytest.raises(ProviderError) as auth_exc:
        await provider.embed_query("hello")
    assert auth_exc.value.code == "gemini_invalid_credentials"
    assert auth_exc.value.retryable is False
    assert secret not in auth_exc.value.message

    not_found_err = genai_errors.APIError(
        code=404,
        response_json={"error": {"message": "Model not found", "status": "NOT_FOUND"}},
    )
    fake_client.aio.models.embed_content = AsyncMock(side_effect=not_found_err)
    with pytest.raises(ProviderError) as nf_exc:
        await provider.embed_query("hello")
    assert nf_exc.value.code == "gemini_model_unavailable"
    assert nf_exc.value.retryable is False

    malformed = SimpleNamespace(embeddings=[SimpleNamespace(values=None)], usage_metadata=None)
    fake_client.aio.models.embed_content = AsyncMock(return_value=malformed)
    with pytest.raises(ProviderError, match="omitted embedding values"):
        await provider.embed_query("hello")


def test_lexical_query_normalization_handles_camel_snake_qualified_and_paths() -> None:
    q1 = normalize_code_query("How does publish_snapshot_atomically handle IndexEngine.run?")
    assert "publish_snapshot_atomically" in q1.exact_identifiers
    assert "IndexEngine.run" in q1.exact_identifiers
    assert "publish" in q1.meaningful_tokens
    assert "snapshot" in q1.meaningful_tokens
    assert "atomically" in q1.meaningful_tokens
    assert "index" in q1.meaningful_tokens
    assert "engine" in q1.meaningful_tokens
    assert "how" not in q1.meaningful_tokens
    assert "does" not in q1.meaningful_tokens
    assert q1.ts_or_query is not None

    q2 = normalize_code_query("src/worker/runner.py getUserProfile")
    assert "src/worker/runner.py" in q2.file_path_terms
    assert "getUserProfile" in q2.exact_identifiers
    assert "user" in q2.meaningful_tokens
    assert "profile" in q2.meaningful_tokens
    assert "py" not in q2.meaningful_tokens
    assert q2.include_tests_equally is False

    q3 = normalize_code_query("Where does classic/parse.ts test safeParseAsync?")
    assert "Where" not in q3.exact_identifiers
    assert "ts" not in q3.meaningful_tokens
    assert q3.include_tests_equally is True


def test_reciprocal_rank_fusion_deduplication_and_tie_breaking() -> None:
    c1 = _sample_chunk(file_path="b.py", start_line=10, dense_rank=1, dense_score=0.95)
    c2 = _sample_chunk(file_path="a.py", start_line=5, dense_rank=2, dense_score=0.80)
    # Same chunk as c1 appears at rank 2 in lexical list -> highest combined RRF score.
    c1_lex = replace(
        c1,
        dense_rank=None,
        dense_score=None,
        lexical_rank=2,
        lexical_score=1.8,
    )
    c3 = _sample_chunk(file_path="c.py", start_line=1, lexical_rank=1, lexical_score=2.5)

    fused = reciprocal_rank_fusion([c1, c2], [c3, c1_lex], rrf_k=60, top_k=5)
    assert len(fused) == 3
    assert fused[0].chunk_id == c1.chunk_id
    assert fused[0].fused_rank == 1
    assert fused[0].dense_rank == 1
    assert fused[0].lexical_rank == 2
    expected_rrf = round((1.0 / 61.0) + (1.0 / 62.0), 8)
    assert fused[0].rrf_score == expected_rrf
    assert set(fused[0].retrieval_sources) == {"dense", "lexical"}

    # Tie-breaker check: equal RRF and best rank -> sorted deterministically by file_path.
    t_b = _sample_chunk(file_path="z_file.py", start_line=1, dense_rank=1)
    t_a = _sample_chunk(file_path="a_file.py", start_line=1, lexical_rank=1)
    tied = reciprocal_rank_fusion([t_b], [t_a], rrf_k=60, top_k=2)
    assert [c.file_path for c in tied] == ["a_file.py", "z_file.py"]


def test_grounded_context_respects_token_budget_and_builds_immutable_links() -> None:
    chunks = [
        _sample_chunk(file_path="src/a.py", start_line=10, end_line=20, source_text="x" * 700),
        _sample_chunk(file_path="src/b.py", start_line=30, end_line=40, source_text="y" * 700),
        _sample_chunk(file_path="src/c.py", start_line=50, end_line=60, source_text="z" * 700),
    ]
    ctx = build_grounded_context(
        chunks,
        owner="pallets",
        name="click",
        commit_sha="fb0a8e1a6283e5267478120a6cc0a01909fff3b0",
        token_budget=520,
    )
    assert len(ctx.items) == 2
    assert ctx.truncated_candidate_count == 1
    assert ctx.total_estimated_tokens <= 520
    assert ctx.items[0].evidence_id == "E1"
    assert ctx.items[0].github_url == build_github_permalink(
        owner="pallets",
        name="click",
        commit_sha="fb0a8e1a6283e5267478120a6cc0a01909fff3b0",
        file_path="src/a.py",
        start_line=10,
        end_line=20,
    )


@pytest.mark.asyncio
async def test_deterministic_test_embedding_provider_is_repeatable() -> None:
    provider = DeterministicTestEmbeddingProvider(dimensions=768)
    q1 = await provider.embed_query("IndexEngine run")
    q2 = await provider.embed_query("IndexEngine run")
    assert q1.vector == q2.vector
    assert len(q1.vector) == 768


def test_embedding_space_is_provider_scoped_and_matches_settings() -> None:
    settings = Settings(_env_file=None, embedding_provider="deterministic_test")
    provider = build_embedding_provider(settings)
    version = settings_embedding_space_version(settings)
    assert version == provider.config_version
    assert len(version) == 64
    assert version != settings.embedding_config_version
    assert version != settings_embedding_space_version(
        settings.model_copy(update={"embedding_provider": "gemini"})
    )
    assert version != embedding_space_version(
        provider_name=settings.embedding_provider,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        config_version=settings.embedding_config_version,
        task_type=provider.document_task_type,
        input_format_version="changed-format",
    )


@pytest.mark.asyncio
async def test_gemini_retry_cannot_bypass_request_reservation() -> None:
    client = MagicMock()
    client.aio.models.embed_content = AsyncMock(
        side_effect=genai_errors.APIError(
            code=429,
            response_json={"error": {"message": "Rate limited", "status": "RESOURCE_EXHAUSTED"}},
        )
    )
    provider = GeminiEmbeddingProvider(
        api_key="test",
        dimensions=128,
        max_retries=3,
        backoff_base_seconds=0,
        client_factory=lambda *_: client,
    )
    reserve = AsyncMock(side_effect=[None, BudgetExceededError("cap")])
    token = embedding_request_reserver.set(reserve)
    try:
        with pytest.raises(BudgetExceededError, match="cap"):
            await provider.embed_documents(
                [EmbeddingDocumentRequest(input_hash="x", text="x", title="x")]
            )
    finally:
        embedding_request_reserver.reset(token)
    assert reserve.await_count == 2
    assert client.aio.models.embed_content.await_count == 1
