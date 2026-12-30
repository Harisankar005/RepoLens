"""Grounded citation-backed RAG synthesis and verification package."""

from repolens_api.rag.citations import (
    CitationValidationResult,
    GroundingStatus,
    VerifiedCitation,
    extract_evidence_ids,
    strip_invalid_citations,
    validate_citations,
)
from repolens_api.rag.generator import (
    DeterministicTestGenerationProvider,
    GeminiGenerationProvider,
    GenerationProvider,
    GenerationResult,
    GenerationStreamChunk,
    GenerationUsage,
    build_generation_provider,
)
from repolens_api.rag.prompts import (
    SYSTEM_INSTRUCTION,
    build_citation_repair_prompt,
    build_rag_user_prompt,
)
from repolens_api.rag.service import RagAnswerResult, RagService, RagStreamEvent

__all__ = [
    "SYSTEM_INSTRUCTION",
    "CitationValidationResult",
    "DeterministicTestGenerationProvider",
    "GeminiGenerationProvider",
    "GenerationProvider",
    "GenerationResult",
    "GenerationStreamChunk",
    "GenerationUsage",
    "GroundingStatus",
    "RagAnswerResult",
    "RagService",
    "RagStreamEvent",
    "VerifiedCitation",
    "build_citation_repair_prompt",
    "build_generation_provider",
    "build_rag_user_prompt",
    "extract_evidence_ids",
    "strip_invalid_citations",
    "validate_citations",
]
