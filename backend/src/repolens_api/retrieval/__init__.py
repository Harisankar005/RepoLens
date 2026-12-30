"""Hybrid code retrieval package (lexical, dense vector, and RRF fusion)."""

from repolens_api.retrieval.dense import dense_search_chunks
from repolens_api.retrieval.lexical import (
    NormalizedCodeQuery,
    lexical_search_chunks,
    normalize_code_query,
)
from repolens_api.retrieval.models import (
    RetrievalFilters,
    RetrievalMode,
    RetrievalResult,
    RetrievedChunk,
    VectorSearchMode,
)

__all__ = [
    "NormalizedCodeQuery",
    "RetrievalFilters",
    "RetrievalMode",
    "RetrievalResult",
    "RetrievedChunk",
    "VectorSearchMode",
    "dense_search_chunks",
    "lexical_search_chunks",
    "normalize_code_query",
]
