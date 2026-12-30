"""Hybrid code retrieval package (lexical, dense vector, and RRF fusion)."""

from repolens_api.retrieval.dense import dense_search_chunks
from repolens_api.retrieval.fusion import (
    EvidenceItem,
    GroundedContext,
    build_github_permalink,
    build_grounded_context,
    reciprocal_rank_fusion,
)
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
from repolens_api.retrieval.service import HybridRetriever

__all__ = [
    "EvidenceItem",
    "GroundedContext",
    "HybridRetriever",
    "NormalizedCodeQuery",
    "RetrievalFilters",
    "RetrievalMode",
    "RetrievalResult",
    "RetrievedChunk",
    "VectorSearchMode",
    "build_github_permalink",
    "build_grounded_context",
    "dense_search_chunks",
    "lexical_search_chunks",
    "normalize_code_query",
    "reciprocal_rank_fusion",
]
