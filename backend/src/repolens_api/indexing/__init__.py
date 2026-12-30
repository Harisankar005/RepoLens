"""Tree-sitter AST parsing and deterministic structural chunking package."""

from repolens_api.indexing.chunker import (
    ChunkConfig,
    GeneratedChunk,
    chunk_fixed_size_baseline,
    chunk_parsed_file,
)
from repolens_api.indexing.languages import (
    AST_SUPPORTED_LANGUAGES,
    detect_language,
    is_ast_supported,
)
from repolens_api.indexing.lexical import (
    build_chunk_lexical_text,
    build_chunk_tsvector_components,
    normalize_code_text,
    split_code_identifier,
)
from repolens_api.indexing.parser import (
    ExtractedSymbol,
    ParsedAstResult,
    compute_line_span,
    parse_source_bytes,
)

__all__ = [
    "AST_SUPPORTED_LANGUAGES",
    "ChunkConfig",
    "ExtractedSymbol",
    "GeneratedChunk",
    "ParsedAstResult",
    "build_chunk_lexical_text",
    "build_chunk_tsvector_components",
    "chunk_fixed_size_baseline",
    "chunk_parsed_file",
    "compute_line_span",
    "detect_language",
    "is_ast_supported",
    "normalize_code_text",
    "parse_source_bytes",
    "split_code_identifier",
]
