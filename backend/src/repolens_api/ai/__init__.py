"""AI provider abstractions and Gemini embedding/generation adapters."""

from repolens_api.ai.embeddings import (
    SUPPORTED_GEMINI_EMBEDDING_MODELS,
    DeterministicTestEmbeddingProvider,
    EmbeddingBatchResponse,
    EmbeddingDocumentRequest,
    EmbeddingModelSpec,
    EmbeddingProvider,
    EmbeddingQueryResponse,
    GeminiEmbeddingProvider,
    build_embedding_cache_key,
    build_embedding_provider,
    estimate_embedding_cost_usd,
    format_chunk_for_embedding,
    format_query_for_embedding,
    l2_normalize,
    validate_embedding_config,
)

__all__ = [
    "SUPPORTED_GEMINI_EMBEDDING_MODELS",
    "DeterministicTestEmbeddingProvider",
    "EmbeddingBatchResponse",
    "EmbeddingDocumentRequest",
    "EmbeddingModelSpec",
    "EmbeddingProvider",
    "EmbeddingQueryResponse",
    "GeminiEmbeddingProvider",
    "build_embedding_cache_key",
    "build_embedding_provider",
    "estimate_embedding_cost_usd",
    "format_chunk_for_embedding",
    "format_query_for_embedding",
    "l2_normalize",
    "validate_embedding_config",
]
