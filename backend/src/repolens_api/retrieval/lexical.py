"""Code-aware lexical query normalization and PostgreSQL tsvector/pg_trgm retrieval."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from repolens_api.indexing.lexical import split_code_identifier
from repolens_api.retrieval.models import RetrievalFilters, RetrievedChunk

# Natural-language question filler words excluded from AND/OR code token matching when
# substantive code/domain tokens exist.
_QUESTION_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "get",
        "has",
        "have",
        "how",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "of",
        "on",
        "or",
        "should",
        "show",
        "tell",
        "that",
        "the",
        "their",
        "this",
        "to",
        "used",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
    }
)

# High-frequency code-question filler verbs/nouns that match most source files when used
# in natural-language queries; excluded from broad OR/symbol filters when specific tokens exist.
_CODE_FILLER_TOKENS = frozenset(
    {
        "class",
        "classes",
        "code",
        "define",
        "defined",
        "definition",
        "file",
        "files",
        "function",
        "functions",
        "handle",
        "handles",
        "handling",
        "implement",
        "implementation",
        "implemented",
        "implements",
        "method",
        "methods",
        "work",
        "working",
        "works",
    }
)

_RAW_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")
_SAFE_TS_TOKEN_RE = re.compile(r"^[a-z0-9_]+$")
_CAMEL_RE = re.compile(r"[a-z][A-Z]")
_TEST_QUERY_WORDS = frozenset({"test", "tests", "testing", "spec", "specs"})
_TEST_PATH_REGEX = (
    r"(^|/)(tests?|__tests__|testing)(/|$)"
    r"|_test\.[A-Za-z0-9]+$"
    r"|\.(test|spec)\.[A-Za-z0-9]+$"
    r"|/test_[^/]+\.py$"
    r"|^test_[^/]+\.py$"
)


@dataclass(frozen=True, slots=True)
class NormalizedCodeQuery:
    """Structured representation of a code search query across lexical signals."""

    raw_query: str
    ts_or_query: str | None
    ts_and_query: str | None
    exact_identifiers: tuple[str, ...]
    file_path_terms: tuple[str, ...]
    meaningful_tokens: tuple[str, ...]
    trgm_query: str = ""
    include_tests_equally: bool = False


def normalize_code_query(query: str) -> NormalizedCodeQuery:
    """Normalize natural language, camelCase, snake_case, qualified names, and file paths."""
    raw = query.strip()
    if not raw:
        return NormalizedCodeQuery(
            raw_query="",
            ts_or_query=None,
            ts_and_query=None,
            exact_identifiers=(),
            file_path_terms=(),
            meaningful_tokens=(),
            trgm_query="",
            include_tests_equally=False,
        )

    raw_parts = _RAW_TOKEN_RE.findall(raw)
    exact_identifiers: list[str] = []
    file_path_terms: list[str] = []
    meaningful_tokens: list[str] = []
    all_split_tokens: list[str] = []

    seen_idents: set[str] = set()
    seen_paths: set[str] = set()
    seen_tokens: set[str] = set()

    for part in raw_parts:
        lowered = part.lower().strip(".:/-")
        if not lowered:
            continue

        is_path_like = "/" in part or (
            "." in part and not part.startswith(".") and len(part.rsplit(".", 1)[-1]) <= 6
        )
        if is_path_like and lowered not in seen_paths:
            seen_paths.add(lowered)
            file_path_terms.append(part.strip())
            # Split stem parts without flooding tsquery with bare extensions like `.ts` or `.py`.
            split_source = part.rsplit(".", 1)[0] if "." in part else part
        else:
            split_source = part

        # Ignore sentence-opening English stopwords (e.g. "Where", "How", "What").
        is_identifier_like = lowered not in _QUESTION_STOPWORDS and (
            "_" in part
            or "." in part
            or "::" in part
            or bool(_CAMEL_RE.search(part))
            or (len(part) >= 2 and part[0].isupper() and any(c.islower() for c in part[1:]))
        )
        if is_identifier_like:
            clean_ident = part.strip(".:")
            if clean_ident and clean_ident.lower() not in seen_idents:
                seen_idents.add(clean_ident.lower())
                exact_identifiers.append(clean_ident)

        for tok in split_code_identifier(split_source):
            if not _SAFE_TS_TOKEN_RE.match(tok):
                continue
            if tok not in all_split_tokens:
                all_split_tokens.append(tok)
            if tok not in _QUESTION_STOPWORDS and tok not in seen_tokens:
                seen_tokens.add(tok)
                meaningful_tokens.append(tok)

    focused_tokens = [t for t in meaningful_tokens if t not in _CODE_FILLER_TOKENS]
    tokens_for_ts = focused_tokens or meaningful_tokens or all_split_tokens
    # Cap tsquery breadth to prevent pathological queries on very long sentences.
    tokens_for_ts = tokens_for_ts[:16]

    ts_or_query = " | ".join(tokens_for_ts) if tokens_for_ts else None
    ts_and_query = " & ".join(tokens_for_ts[:5]) if len(tokens_for_ts) >= 2 else ts_or_query
    trgm_query = " ".join((exact_identifiers[:4] + tokens_for_ts[:6])[:6])[:128] or raw[:128]
    include_tests = any(tok in _TEST_QUERY_WORDS for tok in all_split_tokens)

    return NormalizedCodeQuery(
        raw_query=raw,
        ts_or_query=ts_or_query,
        ts_and_query=ts_and_query,
        exact_identifiers=tuple(exact_identifiers),
        file_path_terms=tuple(file_path_terms),
        meaningful_tokens=tuple(tokens_for_ts),
        trgm_query=trgm_query,
        include_tests_equally=include_tests,
    )


def lexical_search_chunks(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    query: str,
    top_k: int,
    filters: RetrievalFilters | None = None,
) -> list[RetrievedChunk]:
    """Execute parameterized PostgreSQL tsvector + pg_trgm + exact symbol/path retrieval."""
    norm = normalize_code_query(query)
    if not norm.raw_query or (
        norm.ts_or_query is None and not norm.exact_identifiers and not norm.file_path_terms
    ):
        return []

    ident_lowers = [ident.lower() for ident in norm.exact_identifiers]
    # Also include individual substantive tokens >= 3 chars for exact symbol name matching.
    for tok in norm.meaningful_tokens:
        if len(tok) >= 3 and tok not in ident_lowers:
            ident_lowers.append(tok)
    if not ident_lowers:
        ident_lowers = ["__repolens_no_exact_match__"]

    path_patterns = [f"%{p}%" for p in norm.file_path_terms]
    if not path_patterns:
        path_patterns = [f"%{tok}%" for tok in norm.meaningful_tokens if len(tok) >= 4][:4]
    if not path_patterns:
        path_patterns = ["__repolens_no_path_match__"]

    filter_clauses: list[str] = []
    rerank_pool_limit = max(120, top_k * 4)
    test_weight = 1.0 if norm.include_tests_equally else 0.65
    params: dict[str, Any] = {
        "repository_id": repository_id,
        "snapshot_id": snapshot_id,
        "trgm_query": norm.trgm_query,
        "ts_or_query": norm.ts_or_query or "",
        "ts_and_query": norm.ts_and_query or "",
        "ident_lowers": ident_lowers,
        "path_patterns": path_patterns,
        "test_path_regex": _TEST_PATH_REGEX,
        "test_weight": test_weight,
        "pool_limit": rerank_pool_limit,
        "limit_val": max(1, top_k),
    }

    if filters is not None:
        if filters.language:
            filter_clauses.append("AND f.language = :filter_language")
            params["filter_language"] = filters.language
        if filters.path_prefix:
            filter_clauses.append("AND f.path ILIKE :filter_path_prefix")
            params["filter_path_prefix"] = f"{filters.path_prefix.lstrip('/')}%"
        if filters.symbol_type:
            filter_clauses.append(
                """
                AND EXISTS (
                    SELECT 1 FROM symbols sym_f
                    WHERE sym_f.file_id = cc.file_id
                      AND sym_f.snapshot_id = cc.snapshot_id
                      AND sym_f.symbol_type = :filter_symbol_type
                      AND sym_f.start_line <= cc.end_line
                      AND sym_f.end_line >= cc.start_line
                )
                """
            )
            params["filter_symbol_type"] = filters.symbol_type

    extra_filters_sql = "\n".join(filter_clauses)

    # Set pg_trgm similarity threshold within transaction for short identifier matching.
    session.execute(text("SET LOCAL pg_trgm.similarity_threshold = 0.25"))

    # Two-stage materialized CTE plan:
    # 1. matched_chunks scans symbols once for the snapshot instead of correlated subplans.
    # 2. top_pool ranks lightweight chunk IDs + scalar scores before TOAST detoasting
    #    cc.source_text or running word_similarity on only <= rerank_pool_limit rows.
    sql = text(
        f"""
        WITH query_terms AS (
            SELECT
                CASE
                    WHEN :ts_or_query <> '' THEN to_tsquery('simple', :ts_or_query)
                    ELSE NULL
                END AS tsq_or,
                CASE
                    WHEN :ts_and_query <> '' THEN to_tsquery('simple', :ts_and_query)
                    ELSE NULL
                END AS tsq_and
        ),
        matched_chunks AS MATERIALIZED (
            SELECT DISTINCT cc2.id AS chunk_id
            FROM symbols sym
            JOIN code_chunks cc2
              ON cc2.file_id = sym.file_id
             AND cc2.snapshot_id = sym.snapshot_id
             AND sym.start_line <= cc2.end_line
             AND sym.end_line >= cc2.start_line
            WHERE sym.snapshot_id = :snapshot_id
              AND (
                  lower(sym.name) = ANY(:ident_lowers)
                  OR lower(sym.qualified_name) = ANY(:ident_lowers)
              )
        ),
        top_pool AS MATERIALIZED (
            SELECT
                cc.id AS chunk_id,
                s.repository_id,
                f.path AS file_path,
                f.language,
                cc.start_line,
                cc.chunk_uid,
                CASE
                    WHEN qt.tsq_or IS NOT NULL AND cc.search_tsv IS NOT NULL
                    THEN ts_rank(cc.search_tsv, qt.tsq_or)
                    ELSE 0.0
                END AS ts_or_score,
                CASE
                    WHEN qt.tsq_and IS NOT NULL AND cc.search_tsv IS NOT NULL
                    THEN ts_rank(cc.search_tsv, qt.tsq_and)
                    ELSE 0.0
                END AS ts_and_score,
                GREATEST(
                    similarity(coalesce(cc.qualified_name, ''), :trgm_query),
                    similarity(f.path, :trgm_query)
                ) AS name_path_trgm,
                (
                    mc.chunk_id IS NOT NULL
                    OR lower(coalesce(cc.qualified_name, '')) = ANY(:ident_lowers)
                    OR f.path ILIKE ANY(:path_patterns)
                ) AS exact_match,
                CASE
                    WHEN f.path ~* :test_path_regex THEN :test_weight
                    ELSE 1.0
                END AS path_weight
            FROM code_chunks cc
            JOIN files f ON cc.file_id = f.id
            JOIN snapshots s ON cc.snapshot_id = s.id
            CROSS JOIN query_terms qt
            LEFT JOIN matched_chunks mc ON mc.chunk_id = cc.id
            WHERE cc.snapshot_id = :snapshot_id
              AND s.repository_id = :repository_id
              {extra_filters_sql}
              AND (
                  mc.chunk_id IS NOT NULL
                  OR (qt.tsq_and IS NOT NULL AND cc.search_tsv @@ qt.tsq_and)
                  OR lower(coalesce(cc.qualified_name, '')) = ANY(:ident_lowers)
                  OR f.path ILIKE ANY(:path_patterns)
                  OR coalesce(cc.qualified_name, '') % :trgm_query
                  OR f.path % :trgm_query
                  OR (qt.tsq_or IS NOT NULL AND cc.search_tsv @@ qt.tsq_or)
              )
            ORDER BY (
                (
                    (
                        CASE
                            WHEN qt.tsq_or IS NOT NULL AND cc.search_tsv IS NOT NULL
                            THEN ts_rank(cc.search_tsv, qt.tsq_or)
                            ELSE 0.0
                        END
                        + CASE
                            WHEN qt.tsq_and IS NOT NULL AND cc.search_tsv IS NOT NULL
                            THEN ts_rank(cc.search_tsv, qt.tsq_and)
                            ELSE 0.0
                        END * 1.5
                    )
                    + GREATEST(
                        similarity(coalesce(cc.qualified_name, ''), :trgm_query),
                        similarity(f.path, :trgm_query)
                    ) * 0.8
                    + CASE
                        WHEN (
                            mc.chunk_id IS NOT NULL
                            OR lower(coalesce(cc.qualified_name, '')) = ANY(:ident_lowers)
                            OR f.path ILIKE ANY(:path_patterns)
                        )
                        THEN 1.25
                        ELSE 0.0
                    END
                ) * CASE WHEN f.path ~* :test_path_regex THEN :test_weight ELSE 1.0 END
            ) DESC, exact_match DESC, f.path ASC, cc.start_line ASC
            LIMIT :pool_limit
        ),
        reranked AS (
            SELECT
                cc.id AS chunk_id,
                cc.snapshot_id,
                tp.repository_id,
                cc.file_id,
                cc.chunk_uid,
                tp.file_path,
                tp.language,
                cc.chunk_type,
                cc.qualified_name,
                cc.start_line,
                cc.end_line,
                cc.start_byte,
                cc.end_byte,
                cc.source_text,
                cc.content_sha256,
                cc.char_count,
                (tp.ts_or_score + tp.ts_and_score * 1.5) AS ts_score,
                GREATEST(
                    tp.name_path_trgm,
                    word_similarity(:trgm_query, left(cc.source_text, 1200)) * 0.65
                ) AS trgm_score,
                tp.exact_match,
                (
                    (
                        (tp.ts_or_score + tp.ts_and_score * 1.5) * 1.0
                        + GREATEST(
                            tp.name_path_trgm,
                            word_similarity(:trgm_query, left(cc.source_text, 1200)) * 0.65
                        ) * 0.8
                        + CASE WHEN tp.exact_match THEN 1.25 ELSE 0.0 END
                    ) * tp.path_weight
                ) AS total_lexical_score
            FROM top_pool tp
            JOIN code_chunks cc ON cc.id = tp.chunk_id
        )
        SELECT
            chunk_id,
            snapshot_id,
            repository_id,
            file_id,
            chunk_uid,
            file_path,
            language,
            chunk_type,
            qualified_name,
            start_line,
            end_line,
            start_byte,
            end_byte,
            source_text,
            content_sha256,
            char_count,
            ts_score,
            trgm_score,
            exact_match,
            total_lexical_score
        FROM reranked
        ORDER BY total_lexical_score DESC, exact_match DESC,
                 file_path ASC, start_line ASC, chunk_uid ASC
        LIMIT :limit_val
        """
    )

    rows = session.execute(sql, params).all()
    results: list[RetrievedChunk] = []
    for idx, row in enumerate(rows, start=1):
        results.append(
            RetrievedChunk(
                chunk_id=row[0],
                snapshot_id=row[1],
                repository_id=row[2],
                file_id=row[3],
                chunk_uid=str(row[4]),
                file_path=str(row[5]),
                language=str(row[6]),
                chunk_type=str(row[7]),
                qualified_name=str(row[8]) if row[8] is not None else None,
                start_line=int(row[9]),
                end_line=int(row[10]),
                start_byte=int(row[11]),
                end_byte=int(row[12]),
                source_text=str(row[13]),
                content_sha256=str(row[14]),
                char_count=int(row[15]),
                lexical_rank=idx,
                lexical_score=round(float(row[19]), 6),
                lexical_ts_score=round(float(row[16]), 6),
                lexical_trgm_score=round(float(row[17]), 6),
                lexical_exact_match=bool(row[18]),
                retrieval_sources=("lexical",),
            )
        )
    return results
