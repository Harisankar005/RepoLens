"""Provider-independent embedding interface, Gemini adapter, and deterministic test double."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import re
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, Protocol

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import (
    ProviderError,
    RepoLensError,
    ValidationError,
    sanitize_error_message,
)
from repolens_api.db.embedding_store import ChunkForEmbedding
from repolens_api.indexing.lexical import split_code_identifier

EMBEDDING_INPUT_FORMAT_VERSION = "fmt-v1"

# Task-local hook: worker jobs reserve a durable request before each SDK attempt.
embedding_request_reserver: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "embedding_request_reserver", default=None
)


@dataclass(frozen=True, slots=True)
class EmbeddingModelSpec:
    """Verified capability and pricing specification for a Gemini embedding model."""

    model_name: str
    input_token_limit: int
    max_input_chars: int
    min_dimensions: int
    max_dimensions: int
    recommended_dimensions: tuple[int, ...]
    supports_task_type: bool
    supports_batch_list: bool
    auto_normalized_below_3072: bool
    price_per_1m_tokens_usd: float


SUPPORTED_GEMINI_EMBEDDING_MODELS: dict[str, EmbeddingModelSpec] = {
    "gemini-embedding-001": EmbeddingModelSpec(
        model_name="gemini-embedding-001",
        input_token_limit=2048,
        max_input_chars=7500,
        min_dimensions=128,
        max_dimensions=3072,
        recommended_dimensions=(768, 1536, 3072),
        supports_task_type=True,
        supports_batch_list=True,
        auto_normalized_below_3072=False,
        price_per_1m_tokens_usd=0.15,
    ),
    "gemini-embedding-2": EmbeddingModelSpec(
        model_name="gemini-embedding-2",
        input_token_limit=8192,
        max_input_chars=28000,
        min_dimensions=128,
        max_dimensions=3072,
        recommended_dimensions=(768, 1536, 3072),
        supports_task_type=False,
        supports_batch_list=False,
        auto_normalized_below_3072=True,
        price_per_1m_tokens_usd=0.20,
    ),
}


def validate_embedding_config(model_name: str, dimensions: int) -> EmbeddingModelSpec:
    """Validate embedding model identifier and output dimension without silent fallbacks."""
    spec = SUPPORTED_GEMINI_EMBEDDING_MODELS.get(model_name)
    if spec is None:
        supported = ", ".join(sorted(SUPPORTED_GEMINI_EMBEDDING_MODELS))
        raise ValidationError(
            f"Unsupported embedding model '{model_name}'. Supported models: {supported}.",
            code="unsupported_embedding_model",
        )
    if dimensions < spec.min_dimensions or dimensions > spec.max_dimensions:
        raise ValidationError(
            f"Embedding dimension {dimensions} is outside supported range "
            f"[{spec.min_dimensions}, {spec.max_dimensions}] for '{model_name}'.",
            code="invalid_embedding_dimensions",
        )
    return spec


def resolve_document_task_type(model_name: str) -> str:
    """Return the document task type string used in cache keys for a given model."""
    spec = SUPPORTED_GEMINI_EMBEDDING_MODELS.get(model_name)
    return "RETRIEVAL_DOCUMENT" if (spec is None or spec.supports_task_type) else "none"


def embedding_space_version(
    *,
    provider_name: str,
    model_name: str,
    dimensions: int,
    config_version: str,
    task_type: str,
    input_format_version: str = EMBEDDING_INPUT_FORMAT_VERSION,
) -> str:
    """Derive a provider-aware storage namespace fitting the existing 64-char column.

    Unscoped legacy rows are deliberately not compatible; they remain intact.
    """
    payload = json.dumps(
        [provider_name, model_name, dimensions, config_version, task_type, input_format_version],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return "sp1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:60]


def settings_embedding_space_version(settings: Settings) -> str:
    return embedding_space_version(
        provider_name=settings.embedding_provider,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        config_version=settings.embedding_config_version,
        task_type=resolve_document_task_type(settings.embedding_model),
    )


def resolve_max_input_chars(model_name: str) -> int:
    """Return the maximum formatted input character budget for a given embedding model."""
    spec = SUPPORTED_GEMINI_EMBEDDING_MODELS.get(model_name)
    return spec.max_input_chars if spec is not None else 7500


def l2_normalize(values: Sequence[float]) -> tuple[float, ...]:
    """L2-normalize a dense vector for cosine similarity stability."""
    if not values:
        raise ProviderError(
            "Embedding provider returned an empty vector.",
            code="empty_embedding_vector",
        )
    norm_sq = 0.0
    cleaned: list[float] = []
    for raw in values:
        val = float(raw)
        if not math.isfinite(val):
            raise ProviderError(
                "Embedding provider returned non-finite vector values.",
                code="invalid_embedding_vector",
            )
        cleaned.append(val)
        norm_sq += val * val
    norm = math.sqrt(norm_sq)
    if norm <= 0.0:
        raise ProviderError(
            "Embedding provider returned a zero-norm vector.",
            code="zero_norm_embedding_vector",
        )
    return tuple(v / norm for v in cleaned)


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimate (~3.5 chars/token for source code)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.5))


def estimate_embedding_cost_usd(model_name: str, total_tokens: int) -> float:
    """Estimate paid-tier embedding API cost in USD based on published Gemini pricing."""
    spec = SUPPORTED_GEMINI_EMBEDDING_MODELS.get(model_name)
    if spec is None or total_tokens <= 0:
        return 0.0
    return round((total_tokens / 1_000_000.0) * spec.price_per_1m_tokens_usd, 6)


def format_chunk_for_embedding(
    chunk: ChunkForEmbedding,
    *,
    model_name: str,
    max_input_chars: int | None = None,
) -> str:
    """Build deterministic embedding input combining path, symbol context, and source."""
    spec = SUPPORTED_GEMINI_EMBEDDING_MODELS.get(model_name)
    char_limit = max_input_chars or (spec.max_input_chars if spec else 7500)
    title = f"{chunk.file_path}"
    if chunk.qualified_name:
        title = f"{chunk.file_path} :: {chunk.qualified_name}"

    body = (
        f"File: {chunk.file_path}\n"
        f"Language: {chunk.language}\n"
        f"Kind: {chunk.chunk_type}\n"
        f"Symbol: {chunk.qualified_name or 'module'}\n"
        f"Lines: {chunk.start_line}-{chunk.end_line}\n\n"
        f"{chunk.source_text}"
    )
    formatted = f"title: {title} | text: {body}" if model_name == "gemini-embedding-2" else body

    if len(formatted) > char_limit:
        return formatted[:char_limit]
    return formatted


def format_query_for_embedding(
    query_text: str,
    *,
    model_name: str,
    task: Literal["search", "qa"] = "search",
) -> str:
    """Format query text consistently with the selected Gemini embedding model."""
    cleaned = query_text.strip()
    if model_name == "gemini-embedding-2":
        prefix = "code retrieval" if task == "search" else "question answering"
        return f"task: {prefix} | query: {cleaned}"
    return cleaned


def build_embedding_cache_key(
    *,
    model_name: str,
    dimensions: int,
    config_version: str,
    input_text: str,
    task_type: str = "RETRIEVAL_DOCUMENT",
    provider_name: str = "gemini",
    input_format_version: str = EMBEDDING_INPUT_FORMAT_VERSION,
) -> str:
    """Compute SHA-256 cache key over input, format, model, dim, task type, provider, and config."""
    canonical = json.dumps(
        {
            "model_name": model_name,
            "dimensions": dimensions,
            "config_version": config_version,
            "task_type": task_type,
            "provider_name": provider_name,
            "input_format_version": input_format_version,
            "input_text": input_text,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EmbeddingDocumentRequest:
    """Single deduplicated embedding input item."""

    input_hash: str
    text: str
    title: str | None = None


@dataclass(frozen=True, slots=True)
class EmbeddingBatchResponse:
    """Embedding vectors and provider accounting returned for a batch of inputs."""

    vectors_by_hash: dict[str, tuple[float, ...]]
    provider_requests: int
    total_tokens: int
    tokens_reported_by_provider: bool


@dataclass(frozen=True, slots=True)
class EmbeddingQueryResponse:
    """Single query embedding vector with latency/token telemetry."""

    vector: tuple[float, ...]
    total_tokens: int
    tokens_reported_by_provider: bool


class EmbeddingProvider(Protocol):
    """Provider-independent embedding interface."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    @property
    def config_version(self) -> str: ...

    @property
    def max_batch_size(self) -> int: ...

    @property
    def max_input_chars(self) -> int: ...

    @property
    def document_task_type(self) -> str: ...

    async def embed_documents(
        self,
        items: Sequence[EmbeddingDocumentRequest],
    ) -> EmbeddingBatchResponse: ...

    async def embed_query(
        self,
        query_text: str,
        *,
        task: Literal["search", "qa"] = "search",
    ) -> EmbeddingQueryResponse: ...


def _is_retryable_status(status_code: int | None) -> bool:
    return status_code in {408, 429, 500, 502, 503, 504}


def _extract_retry_after_seconds(exc: Exception) -> float | None:
    msg = str(exc)
    for pattern in (
        r"retry[- ]after[:\s]+(\d+(?:\.\d+)?)",
        r"retry\s+in\s+(\d+(?:\.\d+)?)\s*s",
        r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s['\"]",
    ):
        match = re.search(pattern, msg, re.IGNORECASE)
        if match:
            try:
                return min(65.0, max(0.1, float(match.group(1))))
            except ValueError:
                return None
    return None


class GeminiEmbeddingProvider:
    """Production Gemini embedding adapter using the official `google-genai` SDK."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "gemini-embedding-001",
        dimensions: int = 1536,
        config_version: str = "emb-v1",
        max_batch_size: int = 32,
        max_concurrency: int = 4,
        timeout_seconds: float = 30.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        rng: random.Random | None = None,
        client_factory: Callable[[str, int], genai.Client] | None = None,
    ) -> None:
        if not api_key.strip():
            raise ProviderError(
                "Gemini API key is required for Gemini embeddings.",
                code="gemini_api_key_missing",
                status_code=503,
            )
        spec = validate_embedding_config(model_name, dimensions)
        self._api_key = api_key
        self._spec = spec
        self._model_name = model_name
        self._dimensions = dimensions
        self._config_version = embedding_space_version(
            provider_name=self.provider_name,
            model_name=model_name,
            dimensions=dimensions,
            config_version=config_version,
            task_type=self.document_task_type,
        )
        self._max_batch_size = max(1, min(max_batch_size, 100)) if spec.supports_batch_list else 1
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._rng = rng or random.Random()
        timeout_ms = max(1000, int(timeout_seconds * 1000))
        if client_factory is not None:
            self._client = client_factory(api_key, timeout_ms)
        else:
            self._client = genai.Client(
                api_key=api_key,
                http_options=genai_types.HttpOptions(
                    timeout=timeout_ms, retry_options=genai_types.HttpRetryOptions(attempts=1)
                ),
            )

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def config_version(self) -> str:
        return self._config_version

    @property
    def max_batch_size(self) -> int:
        return self._max_batch_size

    @property
    def max_input_chars(self) -> int:
        return self._spec.max_input_chars

    @property
    def document_task_type(self) -> str:
        return "RETRIEVAL_DOCUMENT" if self._spec.supports_task_type else "none"

    async def _call_embed_content_with_retry(
        self,
        *,
        contents: str | list[str],
        task_type: str | None = None,
        title: str | None = None,
    ) -> genai_types.EmbedContentResponse:
        config_kwargs: dict[str, object] = {
            "output_dimensionality": self._dimensions,
        }
        if self._spec.supports_task_type and task_type is not None:
            config_kwargs["task_type"] = task_type
            if (
                title is not None
                and task_type == "RETRIEVAL_DOCUMENT"
                and isinstance(contents, str)
            ):
                config_kwargs["title"] = title[:256]

        config = genai_types.EmbedContentConfig(**config_kwargs)

        last_error: ProviderError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                async with self._semaphore:
                    reserve = embedding_request_reserver.get()
                    if reserve is not None:
                        await reserve()
                    return await asyncio.wait_for(
                        self._client.aio.models.embed_content(
                            model=self._model_name,
                            contents=contents,
                            config=config,
                        ),
                        timeout=self._timeout_seconds,
                    )
            except TimeoutError as exc:
                last_error = ProviderError(
                    f"Gemini embedding request timed out after {self._timeout_seconds}s.",
                    code="gemini_embedding_timeout",
                    status_code=504,
                    retryable=True,
                )
                retry_delay = self._compute_backoff(attempt)
                if attempt >= self._max_retries:
                    raise last_error from exc
                await asyncio.sleep(retry_delay)
            except genai_errors.APIError as exc:
                code_int = getattr(exc, "code", None)
                status_str = str(getattr(exc, "status", "") or "").upper()
                sanitized = sanitize_error_message(str(exc), secrets=(self._api_key,))
                is_auth_err = (
                    code_int in {401, 403}
                    or "UNAUTHENTICATED" in status_str
                    or "PERMISSION_DENIED" in status_str
                    or "API_KEY_INVALID" in str(exc).upper()
                )
                is_not_found = code_int == 404 or "NOT_FOUND" in status_str
                if is_auth_err:
                    raise ProviderError(
                        f"Gemini embedding authentication failed: {sanitized[:300]}",
                        code="gemini_invalid_credentials",
                        status_code=401,
                        retryable=False,
                    ) from exc
                if is_not_found:
                    raise ProviderError(
                        f"Gemini embedding model '{self._model_name}' unavailable: "
                        f"{sanitized[:300]}",
                        code="gemini_model_unavailable",
                        status_code=502,
                        retryable=False,
                    ) from exc
                retryable = _is_retryable_status(code_int) or "RESOURCE_EXHAUSTED" in status_str
                http_status = 429 if code_int == 429 else 502
                last_error = ProviderError(
                    f"Gemini embedding API error ({code_int or status_str or 'error'}): "
                    f"{sanitized[:300]}",
                    code="gemini_rate_limited" if code_int == 429 else "gemini_api_error",
                    status_code=http_status,
                    retryable=retryable,
                )
                if not retryable or attempt >= self._max_retries:
                    raise last_error from exc
                retry_after = _extract_retry_after_seconds(exc)
                delay = retry_after if retry_after is not None else self._compute_backoff(attempt)
                await asyncio.sleep(delay)
            except RepoLensError:
                raise
            except Exception as exc:
                sanitized = sanitize_error_message(str(exc), secrets=(self._api_key,))
                last_error = ProviderError(
                    f"Unexpected Gemini embedding transport failure ({type(exc).__name__}): "
                    f"{sanitized[:250]}",
                    code="gemini_transport_error",
                    status_code=502,
                    retryable=True,
                )
                if attempt >= self._max_retries:
                    raise last_error from exc
                await asyncio.sleep(self._compute_backoff(attempt))

        assert last_error is not None
        raise last_error

    def _compute_backoff(self, attempt: int) -> float:
        base = self._backoff_base_seconds * (2**attempt)
        jitter = self._rng.uniform(0.0, max(0.1, base * 0.5))
        return float(min(60.0, base + jitter))

    def _validate_and_normalize_vector(
        self, raw_values: Sequence[float] | None
    ) -> tuple[float, ...]:
        if raw_values is None:
            raise ProviderError(
                "Gemini embedding response omitted embedding values.",
                code="empty_embedding_vector",
            )
        if len(raw_values) != self._dimensions:
            raise ProviderError(
                f"Embedding dimension mismatch for '{self._model_name}': "
                f"expected {self._dimensions}, got {len(raw_values)}.",
                code="embedding_dimension_mismatch",
            )
        return l2_normalize(raw_values)

    async def embed_documents(
        self,
        items: Sequence[EmbeddingDocumentRequest],
    ) -> EmbeddingBatchResponse:
        if not items:
            return EmbeddingBatchResponse(
                vectors_by_hash={},
                provider_requests=0,
                total_tokens=0,
                tokens_reported_by_provider=False,
            )

        vectors_by_hash: dict[str, tuple[float, ...]] = {}
        provider_requests = 0
        total_tokens = 0
        reported_tokens = False

        if self._spec.supports_batch_list:
            for start in range(0, len(items), self._max_batch_size):
                batch = items[start : start + self._max_batch_size]
                texts = [item.text for item in batch]
                resp = await self._call_embed_content_with_retry(
                    contents=texts,
                    task_type="RETRIEVAL_DOCUMENT",
                )
                provider_requests += 1
                embeddings = resp.embeddings or []
                if len(embeddings) != len(batch):
                    raise ProviderError(
                        f"Gemini batch embedding count mismatch: "
                        f"requested {len(batch)}, received {len(embeddings)}.",
                        code="embedding_batch_mismatch",
                    )
                for item, emb in zip(batch, embeddings, strict=True):
                    vectors_by_hash[item.input_hash] = self._validate_and_normalize_vector(
                        emb.values
                    )
                usage = getattr(resp, "usage_metadata", None)
                tok = getattr(usage, "total_token_count", None) or getattr(
                    usage, "prompt_token_count", None
                )
                if isinstance(tok, int) and tok > 0:
                    total_tokens += tok
                    reported_tokens = True
                else:
                    total_tokens += sum(estimate_tokens(item.text) for item in batch)
        else:

            async def _embed_one(
                item: EmbeddingDocumentRequest,
            ) -> tuple[str, tuple[float, ...], int, bool]:
                resp = await self._call_embed_content_with_retry(
                    contents=item.text,
                    task_type="RETRIEVAL_DOCUMENT",
                    title=item.title,
                )
                embeddings = resp.embeddings or []
                if len(embeddings) != 1:
                    raise ProviderError(
                        f"Expected 1 embedding vector, received {len(embeddings)}.",
                        code="embedding_batch_mismatch",
                    )
                vec = self._validate_and_normalize_vector(embeddings[0].values)
                usage = getattr(resp, "usage_metadata", None)
                tok = getattr(usage, "total_token_count", None) or getattr(
                    usage, "prompt_token_count", None
                )
                if isinstance(tok, int) and tok > 0:
                    return item.input_hash, vec, tok, True
                return item.input_hash, vec, estimate_tokens(item.text), False

            results = await asyncio.gather(*(_embed_one(item) for item in items))
            for input_hash, vec, tok, is_rep in results:
                vectors_by_hash[input_hash] = vec
                provider_requests += 1
                total_tokens += tok
                reported_tokens = reported_tokens or is_rep

        return EmbeddingBatchResponse(
            vectors_by_hash=vectors_by_hash,
            provider_requests=provider_requests,
            total_tokens=total_tokens,
            tokens_reported_by_provider=reported_tokens,
        )

    async def embed_query(
        self,
        query_text: str,
        *,
        task: Literal["search", "qa"] = "search",
    ) -> EmbeddingQueryResponse:
        formatted = format_query_for_embedding(
            query_text,
            model_name=self._model_name,
            task=task,
        )
        task_type = "CODE_RETRIEVAL_QUERY" if task == "search" else "QUESTION_ANSWERING"
        resp = await self._call_embed_content_with_retry(
            contents=formatted,
            task_type=task_type,
        )
        embeddings = resp.embeddings or []
        if len(embeddings) != 1:
            raise ProviderError(
                f"Expected 1 query embedding vector, received {len(embeddings)}.",
                code="embedding_batch_mismatch",
            )
        vec = self._validate_and_normalize_vector(embeddings[0].values)
        usage = getattr(resp, "usage_metadata", None)
        tok = getattr(usage, "total_token_count", None) or getattr(
            usage, "prompt_token_count", None
        )
        if isinstance(tok, int) and tok > 0:
            return EmbeddingQueryResponse(
                vector=vec,
                total_tokens=tok,
                tokens_reported_by_provider=True,
            )
        return EmbeddingQueryResponse(
            vector=vec,
            total_tokens=estimate_tokens(formatted),
            tokens_reported_by_provider=False,
        )


class DeterministicTestEmbeddingProvider:
    """Deterministic, offline feature-hashing embedding provider for CI and test suites."""

    def __init__(
        self,
        *,
        model_name: str = "gemini-embedding-001",
        dimensions: int = 1536,
        config_version: str = "emb-v1",
        max_batch_size: int = 32,
    ) -> None:
        spec = validate_embedding_config(model_name, dimensions)
        self._spec = spec
        self._model_name = model_name
        self._dimensions = dimensions
        self._config_version = embedding_space_version(
            provider_name=self.provider_name,
            model_name=model_name,
            dimensions=dimensions,
            config_version=config_version,
            task_type=self.document_task_type,
        )
        self._max_batch_size = max(1, max_batch_size)

    @property
    def provider_name(self) -> str:
        return "deterministic_test"

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def config_version(self) -> str:
        return self._config_version

    @property
    def max_batch_size(self) -> int:
        return self._max_batch_size

    @property
    def max_input_chars(self) -> int:
        return self._spec.max_input_chars

    @property
    def document_task_type(self) -> str:
        return "RETRIEVAL_DOCUMENT" if self._spec.supports_task_type else "none"

    def _embed_text(self, text: str) -> tuple[float, ...]:
        buckets = [0.0] * self._dimensions
        tokens = split_code_identifier(text)
        if not tokens:
            tokens = ["empty"]
        for tok in tokens:
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=16).digest()
            idx1 = int.from_bytes(digest[:4], "little") % self._dimensions
            idx2 = int.from_bytes(digest[4:8], "little") % self._dimensions
            sign1 = 1.0 if (digest[8] & 1) == 0 else -1.0
            sign2 = 1.0 if (digest[9] & 1) == 0 else -1.0
            buckets[idx1] += sign1 * 1.0
            buckets[idx2] += sign2 * 0.5
        # Add trigram signal so partial/camel identifiers align cleanly.
        lowered = re.sub(r"\s+", " ", text.lower())
        for i in range(0, max(0, len(lowered) - 2), 2):
            tri = lowered[i : i + 3]
            digest = hashlib.blake2b(tri.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self._dimensions
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            buckets[idx] += sign * 0.25
        return l2_normalize(buckets)

    async def embed_documents(
        self,
        items: Sequence[EmbeddingDocumentRequest],
    ) -> EmbeddingBatchResponse:
        vectors = {item.input_hash: self._embed_text(item.text) for item in items}
        batch_count = math.ceil(len(items) / self._max_batch_size) if items else 0
        total_tokens = sum(estimate_tokens(item.text) for item in items)
        return EmbeddingBatchResponse(
            vectors_by_hash=vectors,
            provider_requests=batch_count,
            total_tokens=total_tokens,
            tokens_reported_by_provider=False,
        )

    async def embed_query(
        self,
        query_text: str,
        *,
        task: Literal["search", "qa"] = "search",
    ) -> EmbeddingQueryResponse:
        formatted = format_query_for_embedding(
            query_text,
            model_name=self._model_name,
            task=task,
        )
        return EmbeddingQueryResponse(
            vector=self._embed_text(formatted),
            total_tokens=estimate_tokens(formatted),
            tokens_reported_by_provider=False,
        )


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    """Construct the explicitly configured embedding provider without silent fallbacks."""
    validate_embedding_config(settings.embedding_model, settings.embedding_dimensions)
    if settings.embedding_provider == "deterministic_test":
        return DeterministicTestEmbeddingProvider(
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
            max_batch_size=settings.embedding_batch_size,
        )
    if settings.embedding_provider == "gemini":
        api_key = (
            settings.gemini_api_key.get_secret_value().strip()
            if settings.gemini_api_key is not None
            else ""
        )
        if not api_key:
            raise ProviderError(
                "GEMINI_API_KEY is not configured. Configure GEMINI_API_KEY to run "
                "Gemini embeddings.",
                code="gemini_api_key_missing",
                status_code=503,
            )
        return GeminiEmbeddingProvider(
            api_key=api_key,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings.embedding_config_version,
            max_batch_size=settings.embedding_batch_size,
            max_concurrency=settings.embedding_max_concurrency,
            timeout_seconds=settings.embedding_timeout_seconds,
            max_retries=settings.embedding_max_retries,
            backoff_base_seconds=settings.embedding_backoff_base_seconds,
        )
    raise ValidationError(
        f"Unsupported embedding provider '{settings.embedding_provider}'.",
        code="unsupported_embedding_provider",
    )
