"""Code-aware lexical normalization for identifiers, paths, and source chunks."""

from __future__ import annotations

import re

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9_]+")


def split_code_identifier(identifier: str) -> list[str]:
    """Split a code identifier or path segment into exact + camelCase/snake_case subtokens."""
    if not identifier:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)

    # Preserve exact compound fragments split by path/module delimiters.
    for part in _TOKEN_SPLIT_RE.split(identifier):
        if not part:
            continue
        _add(part)
        # Split camelCase / PascalCase boundaries inside each part.
        camel_split = _CAMEL_BOUNDARY_RE.sub(r"\1\3 \2\4", part)
        for sub in camel_split.split():
            for snake in sub.split("_"):
                if snake:
                    _add(snake)
    return tokens


def normalize_code_text(text: str, *, max_tokens: int = 1200) -> str:
    """Produce a space-joined, code-aware token stream preserving exact and split tokens."""
    tokens: list[str] = []
    seen_counts: dict[str, int] = {}
    for raw_part in _TOKEN_SPLIT_RE.split(text):
        if not raw_part:
            continue
        for tok in split_code_identifier(raw_part):
            # Cap repeated boilerplate tokens per chunk to keep tsvector compact and balanced.
            count = seen_counts.get(tok, 0)
            if count >= 6:
                continue
            seen_counts[tok] = count + 1
            tokens.append(tok)
            if len(tokens) >= max_tokens:
                return " ".join(tokens)
    return " ".join(tokens)


def build_chunk_lexical_text(
    *,
    file_path: str,
    qualified_name: str | None,
    chunk_type: str,
    source_text: str,
) -> str:
    """Build normalized lexical text combining file path, symbol, type, and source tokens."""
    parts = [
        normalize_code_text(file_path, max_tokens=64),
        normalize_code_text(qualified_name or "", max_tokens=64),
        chunk_type.lower(),
        normalize_code_text(source_text, max_tokens=1000),
    ]
    return " ".join(part for part in parts if part)


def build_chunk_tsvector_components(
    *,
    file_path: str,
    qualified_name: str | None,
    chunk_type: str,
    source_text: str,
) -> tuple[str, str]:
    """Return `(weight_a_text, weight_b_text)` for PostgreSQL weighted tsvector creation."""
    weight_a = " ".join(
        part
        for part in (
            normalize_code_text(file_path, max_tokens=64),
            normalize_code_text(qualified_name or "", max_tokens=64),
        )
        if part
    )
    weight_b = " ".join(
        part
        for part in (
            chunk_type.lower(),
            normalize_code_text(source_text, max_tokens=1000),
        )
        if part
    )
    return weight_a, weight_b
