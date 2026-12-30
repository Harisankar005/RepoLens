"""Reciprocal Rank Fusion (RRF) and token-budget-aware grounded context construction."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from urllib.parse import quote

from repolens_api.ai.embeddings import estimate_tokens
from repolens_api.retrieval.models import RetrievedChunk


def build_github_permalink(
    *,
    owner: str,
    name: str,
    commit_sha: str,
    file_path: str,
    start_line: int,
    end_line: int,
) -> str:
    """Construct an immutable GitHub blob permalink pinned to exact commit SHA and line range."""
    encoded_path = quote(file_path.lstrip("/"), safe="/-_.~")
    anchor = f"#L{start_line}" if start_line == end_line else f"#L{start_line}-L{end_line}"
    return f"https://github.com/{owner}/{name}/blob/{commit_sha}/{encoded_path}{anchor}"


def reciprocal_rank_fusion(
    dense_chunks: Sequence[RetrievedChunk],
    lexical_chunks: Sequence[RetrievedChunk],
    *,
    rrf_k: int = 60,
    top_k: int = 10,
) -> list[RetrievedChunk]:
    """Fuse independently ranked dense and lexical results via Reciprocal Rank Fusion.

    RRF(d) = sum_i 1 / (k + rank_i(d)), using 1-based ranks and deterministic tie-breaking.
    """
    if rrf_k < 1:
        raise ValueError("rrf_k must be >= 1.")
    if top_k < 1:
        return []

    by_id: dict[uuid.UUID, RetrievedChunk] = {}
    scores: dict[uuid.UUID, float] = {}
    best_rank: dict[uuid.UUID, int] = {}

    for fallback_idx, chunk in enumerate(dense_chunks, start=1):
        rank = chunk.dense_rank if chunk.dense_rank is not None else fallback_idx
        cid = chunk.chunk_id
        scores[cid] = scores.get(cid, 0.0) + (1.0 / (rrf_k + rank))
        best_rank[cid] = min(best_rank.get(cid, rank), rank)
        existing = by_id.get(cid)
        if existing is None:
            by_id[cid] = replace(
                chunk,
                dense_rank=rank,
                retrieval_sources=("dense",),
            )
        else:
            sources = tuple(dict.fromkeys((*existing.retrieval_sources, "dense")))
            by_id[cid] = replace(
                existing,
                dense_rank=rank,
                dense_score=chunk.dense_score,
                retrieval_sources=sources,
            )

    for fallback_idx, chunk in enumerate(lexical_chunks, start=1):
        rank = chunk.lexical_rank if chunk.lexical_rank is not None else fallback_idx
        cid = chunk.chunk_id
        scores[cid] = scores.get(cid, 0.0) + (1.0 / (rrf_k + rank))
        best_rank[cid] = min(best_rank.get(cid, rank), rank)
        existing = by_id.get(cid)
        if existing is None:
            by_id[cid] = replace(
                chunk,
                lexical_rank=rank,
                retrieval_sources=("lexical",),
            )
        else:
            sources = tuple(dict.fromkeys((*existing.retrieval_sources, "lexical")))
            by_id[cid] = replace(
                existing,
                lexical_rank=rank,
                lexical_score=chunk.lexical_score,
                lexical_ts_score=chunk.lexical_ts_score,
                lexical_trgm_score=chunk.lexical_trgm_score,
                lexical_exact_match=chunk.lexical_exact_match,
                retrieval_sources=sources,
            )

    ordered_ids = sorted(
        by_id.keys(),
        key=lambda cid: (
            -round(scores[cid], 12),
            best_rank[cid],
            by_id[cid].file_path,
            by_id[cid].start_line,
            by_id[cid].chunk_uid,
        ),
    )

    fused: list[RetrievedChunk] = []
    for fused_rank, cid in enumerate(ordered_ids[:top_k], start=1):
        chunk = by_id[cid]
        fused.append(
            replace(
                chunk,
                rrf_score=round(scores[cid], 8),
                fused_rank=fused_rank,
            )
        )
    return fused


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """Single retrieved evidence excerpt tagged with a server-assigned evidence ID."""

    evidence_id: str
    chunk: RetrievedChunk
    github_url: str
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class GroundedContext:
    """Token-budgeted evidence bundle ready for citation-enforced generation."""

    items: tuple[EvidenceItem, ...]
    evidence_by_id: dict[str, EvidenceItem]
    total_estimated_tokens: int
    token_budget: int
    truncated_candidate_count: int


def build_grounded_context(
    chunks: Sequence[RetrievedChunk],
    *,
    owner: str,
    name: str,
    commit_sha: str,
    token_budget: int = 6000,
) -> GroundedContext:
    """Pack ranked chunks into a bounded token budget with unique evidence identifiers."""
    items: list[EvidenceItem] = []
    evidence_by_id: dict[str, EvidenceItem] = {}
    used_tokens = 0
    truncated = 0

    for idx, chunk in enumerate(chunks, start=1):
        header_tokens = 45
        body_tokens = estimate_tokens(chunk.source_text)
        item_tokens = header_tokens + body_tokens
        if used_tokens + item_tokens > token_budget:
            if not items and token_budget > header_tokens + 60:
                # Fit at least the top chunk (trimmed) if a single chunk exceeds budget.
                allowed_chars = max(200, int((token_budget - header_tokens) * 3.2))
                trimmed_chunk = replace(chunk, source_text=chunk.source_text[:allowed_chars])
                item_tokens = header_tokens + estimate_tokens(trimmed_chunk.source_text)
                chunk = trimmed_chunk
            else:
                truncated = len(chunks) - len(items)
                break

        eid = f"E{idx}"
        permalink = build_github_permalink(
            owner=owner,
            name=name,
            commit_sha=commit_sha,
            file_path=chunk.file_path,
            start_line=chunk.start_line,
            end_line=chunk.end_line,
        )
        item = EvidenceItem(
            evidence_id=eid,
            chunk=chunk,
            github_url=permalink,
            estimated_tokens=item_tokens,
        )
        items.append(item)
        evidence_by_id[eid] = item
        used_tokens += item_tokens

    return GroundedContext(
        items=tuple(items),
        evidence_by_id=evidence_by_id,
        total_estimated_tokens=used_tokens,
        token_budget=token_budget,
        truncated_candidate_count=truncated,
    )
