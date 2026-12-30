"""Question-agnostic evidence sufficiency assessment before RAG generation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from repolens_api.indexing.lexical import split_code_identifier
from repolens_api.retrieval.lexical import normalize_code_query
from repolens_api.retrieval.models import RetrievedChunk

_CAMEL_OR_SEP_RE = re.compile(r"([._:$]|::|[a-z][A-Z])")
_PATH_EXT_RE = re.compile(r"\.(py|go|ts|tsx|js|jsx|rs|java|rb|sql|md|json|ya?ml|toml)$", re.I)

# General English and codebase-navigation words that do not carry domain-specific meaning
# when deciding whether retrieved code actually addresses a question's topic.
_GENERIC_QUERY_WORDS = frozenset(
    {
        "about",
        "actually",
        "after",
        "also",
        "and",
        "another",
        "any",
        "architecture",
        "avoid",
        "based",
        "before",
        "behavior",
        "behaviour",
        "between",
        "both",
        "build",
        "builds",
        "built",
        "bundled",
        "call",
        "called",
        "calling",
        "calls",
        "can",
        "change",
        "check",
        "checks",
        "choose",
        "class",
        "classes",
        "code",
        "codebase",
        "config",
        "configuration",
        "configure",
        "configured",
        "configures",
        "configuring",
        "connect",
        "construct",
        "contain",
        "contains",
        "coordinate",
        "create",
        "created",
        "creates",
        "current",
        "custom",
        "data",
        "default",
        "defaults",
        "define",
        "defined",
        "defines",
        "definition",
        "delegate",
        "delegates",
        "detail",
        "details",
        "different",
        "does",
        "during",
        "each",
        "ensure",
        "entry",
        "error",
        "errors",
        "example",
        "execute",
        "executes",
        "exist",
        "exists",
        "explain",
        "fail",
        "failed",
        "failing",
        "fails",
        "failure",
        "file",
        "files",
        "find",
        "flow",
        "format",
        "from",
        "function",
        "functions",
        "generate",
        "generates",
        "get",
        "give",
        "guard",
        "guards",
        "handle",
        "handled",
        "handles",
        "handling",
        "happens",
        "helper",
        "helpers",
        "how",
        "identify",
        "implement",
        "implementation",
        "implemented",
        "implements",
        "include",
        "includes",
        "info",
        "initialize",
        "initialized",
        "inside",
        "interact",
        "interaction",
        "into",
        "invoke",
        "invokes",
        "its",
        "keep",
        "kind",
        "logic",
        "main",
        "make",
        "makes",
        "manage",
        "method",
        "methods",
        "mode",
        "module",
        "modules",
        "name",
        "named",
        "need",
        "new",
        "object",
        "objects",
        "only",
        "option",
        "options",
        "order",
        "other",
        "output",
        "overview",
        "package",
        "packages",
        "part",
        "parts",
        "pass",
        "passed",
        "perform",
        "performs",
        "point",
        "points",
        "preserve",
        "preserves",
        "process",
        "provide",
        "provides",
        "purpose",
        "question",
        "read",
        "reading",
        "receive",
        "related",
        "repo",
        "repository",
        "request",
        "required",
        "resolve",
        "resolves",
        "response",
        "responsibility",
        "return",
        "returned",
        "returns",
        "right",
        "run",
        "runs",
        "running",
        "same",
        "see",
        "set",
        "sets",
        "should",
        "show",
        "specific",
        "start",
        "state",
        "step",
        "steps",
        "store",
        "stored",
        "stores",
        "structure",
        "such",
        "support",
        "supported",
        "supports",
        "system",
        "take",
        "tell",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "this",
        "those",
        "through",
        "together",
        "trigger",
        "triggers",
        "type",
        "types",
        "under",
        "underlying",
        "understand",
        "unsupported",
        "use",
        "used",
        "uses",
        "using",
        "v1",
        "v2",
        "v3",
        "v4",
        "valid",
        "validate",
        "validates",
        "validation",
        "value",
        "values",
        "version",
        "versions",
        "way",
        "what",
        "when",
        "where",
        "whether",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "within",
        "without",
        "work",
        "working",
        "works",
        "would",
        "write",
    }
)


@dataclass(frozen=True, slots=True)
class EvidenceSufficiencyAssessment:
    """Result of evaluating whether retrieved chunks can support answering the question."""

    sufficient: bool
    reason_code: str
    explanation: str
    missing_terms: tuple[str, ...] = ()
    concept_coverage: float = 0.0
    max_chunk_concept_matches: int = 0


def _chunk_search_corpus(chunk: RetrievedChunk) -> tuple[str, set[str]]:
    raw = f"{chunk.file_path}\n{chunk.qualified_name or ''}\n{chunk.source_text}".lower()
    tokens = set(split_code_identifier(raw))
    return raw, tokens


def _concept_in_chunk(concept: str, raw_lower: str, split_tokens: set[str]) -> bool:
    if concept in split_tokens:
        return True
    return bool(len(concept) >= 4 and concept in raw_lower)


def assess_evidence_sufficiency(
    *,
    question: str,
    owner: str,
    name: str,
    chunks: Sequence[RetrievedChunk],
) -> EvidenceSufficiencyAssessment:
    """Assess whether retrieved chunks plausibly contain sufficient grounding evidence.

    Detects:
    - Empty retrieval results
    - Ambiguous / underspecified prompts with zero domain/symbol anchors
    - Explicit queried symbols absent from all retrieved chunks
    - Explicit source file paths absent from retrieved paths
    - Unrelated / false-premise / unsupported architectural claims whose substantive
      technical concepts are missing from retrieved evidence
    """
    if not chunks:
        return EvidenceSufficiencyAssessment(
            sufficient=False,
            reason_code="no_chunks_retrieved",
            explanation=(
                "No relevant code chunks were retrieved from the indexed snapshot to answer "
                "this question."
            ),
        )

    norm = normalize_code_query(question)
    repo_tokens = set(split_code_identifier(owner)) | set(split_code_identifier(name))
    repo_tokens.discard("")

    # Build chunk-level token/substring indexes once.
    chunk_corpora = [_chunk_search_corpus(ch) for ch in chunks]
    combined_raw = "\n".join(raw for raw, _ in chunk_corpora)
    combined_tokens: set[str] = set()
    for _, toks in chunk_corpora:
        combined_tokens.update(toks)

    # 1. Explicit file-path references (must look like real source paths with extensions).
    explicit_paths = [
        p
        for p in norm.file_path_terms
        if "/" in p and _PATH_EXT_RE.search(p) and not p.lower().startswith("http")
    ]
    missing_paths: list[str] = []
    for path_term in explicit_paths:
        lower_path = path_term.lower().lstrip("./")
        base_name = lower_path.rsplit("/", 1)[-1]
        if not any(
            lower_path in ch.file_path.lower()
            or ch.file_path.lower().endswith(f"/{base_name}")
            or ch.file_path.lower() == base_name
            for ch in chunks
        ):
            missing_paths.append(path_term)
    if explicit_paths and len(missing_paths) == len(explicit_paths):
        return EvidenceSufficiencyAssessment(
            sufficient=False,
            reason_code="missing_queried_path",
            explanation=(
                f"None of the retrieved excerpts belong to the referenced file path(s): "
                f"{', '.join(missing_paths)}."
            ),
            missing_terms=tuple(missing_paths),
        )

    # 2. Explicit code symbol anchors (camelCase, dotted, snake_case, or $-prefixed).
    symbol_anchors: list[str] = []
    for ident in norm.exact_identifiers:
        ident_clean = ident.strip("()`'\"")
        ident_lower = ident_clean.lower()
        if not ident_clean or ident_lower in repo_tokens or ident_lower in _GENERIC_QUERY_WORDS:
            continue
        if _PATH_EXT_RE.search(ident_clean):
            continue
        if _CAMEL_OR_SEP_RE.search(ident_clean):
            symbol_anchors.append(ident_clean)

    missing_symbols: list[str] = []
    for sym in symbol_anchors:
        sym_lower = sym.lower()
        if sym_lower in combined_raw:
            continue
        parts = [
            t
            for t in split_code_identifier(sym_lower)
            if len(t) >= 3 and t not in repo_tokens and t not in _GENERIC_QUERY_WORDS
        ]
        # Require all non-trivial symbol components to co-occur in at least one chunk.
        co_occurs = bool(parts) and any(
            all(_concept_in_chunk(part, raw, toks) for part in parts) for raw, toks in chunk_corpora
        )
        if not co_occurs:
            missing_symbols.append(sym)

    if symbol_anchors and len(missing_symbols) == len(symbol_anchors):
        return EvidenceSufficiencyAssessment(
            sufficient=False,
            reason_code="missing_queried_symbol",
            explanation=(
                f"The queried symbol(s) ({', '.join(missing_symbols)}) do not appear in the "
                f"retrieved source excerpts for {owner}/{name}."
            ),
            missing_terms=tuple(missing_symbols),
        )

    # 3. Domain-concept coverage check across retrieved chunks.
    substantive_concepts: list[str] = []
    seen_concepts: set[str] = set()
    for tok in norm.meaningful_tokens:
        if (
            len(tok) >= 3
            and tok not in repo_tokens
            and tok not in _GENERIC_QUERY_WORDS
            and tok not in seen_concepts
        ):
            seen_concepts.add(tok)
            substantive_concepts.append(tok)

    chunk_sym_tokens: set[str] = set()
    for ch in chunks:
        if ch.qualified_name:
            chunk_sym_tokens.update(split_code_identifier(ch.qualified_name))

    matched_chunk_symbols = [
        t
        for t in norm.meaningful_tokens
        if t in chunk_sym_tokens or (t in combined_tokens and t not in _GENERIC_QUERY_WORDS)
    ]

    if not substantive_concepts and not symbol_anchors and not explicit_paths:
        if matched_chunk_symbols:
            return EvidenceSufficiencyAssessment(
                sufficient=True,
                reason_code="ok",
                explanation="Retrieved chunks match a symbol name referenced in the question.",
                concept_coverage=1.0,
                max_chunk_concept_matches=len(matched_chunk_symbols),
            )
        return EvidenceSufficiencyAssessment(
            sufficient=False,
            reason_code="ambiguous_question",
            explanation=(
                "The question does not reference any specific symbol, file path, or technical "
                "concept present in the retrieved repository excerpts."
            ),
        )

    if substantive_concepts:
        matched_global = [
            c for c in substantive_concepts if _concept_in_chunk(c, combined_raw, combined_tokens)
        ]
        missing_concepts = [c for c in substantive_concepts if c not in matched_global]
        coverage = len(matched_global) / len(substantive_concepts)
        max_chunk_matches = max(
            sum(1 for c in substantive_concepts if _concept_in_chunk(c, raw, toks))
            for raw, toks in chunk_corpora
        )

        # If a majority of concrete domain terms are absent from all retrieved excerpts
        # and no explicit symbol anchor was verified, treat evidence as insufficient.
        if (
            len(missing_concepts) >= 2
            and coverage < 0.55
            and (max_chunk_matches < 2 or coverage < 0.45)
        ):
            return EvidenceSufficiencyAssessment(
                sufficient=False,
                reason_code="insufficient_concept_coverage",
                explanation=(
                    "Retrieved repository excerpts lack evidence for key concepts in the question "
                    f"({', '.join(missing_concepts[:5])})."
                ),
                missing_terms=tuple(missing_concepts),
                concept_coverage=round(coverage, 4),
                max_chunk_concept_matches=max_chunk_matches,
            )

        return EvidenceSufficiencyAssessment(
            sufficient=True,
            reason_code="ok",
            explanation="Retrieved chunks cover the queried domain concepts.",
            missing_terms=tuple(missing_concepts),
            concept_coverage=round(coverage, 4),
            max_chunk_concept_matches=max_chunk_matches,
        )

    return EvidenceSufficiencyAssessment(
        sufficient=True,
        reason_code="ok",
        explanation="Retrieved chunks cover explicit symbol or path anchors.",
        concept_coverage=1.0,
        max_chunk_concept_matches=len(symbol_anchors) + len(explicit_paths),
    )
