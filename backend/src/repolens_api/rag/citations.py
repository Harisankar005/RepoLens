"""Server-side citation parsing, provenance validation, and repair verification."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Literal

from repolens_api.retrieval.fusion import EvidenceItem, GroundedContext

_CITATION_GROUP_RE = re.compile(r"\[(E\d+(?:\s*,\s*E\d+)*)\]")
_SINGLE_EID_RE = re.compile(r"E\d+")
_INSUFFICIENT_PREFIX_RE = re.compile(r"^\s*INSUFFICIENT_EVIDENCE\s*:", re.IGNORECASE)

GroundingStatus = Literal["verified", "repaired_verified", "insufficient_evidence"]


@dataclass(frozen=True, slots=True)
class VerifiedCitation:
    """Server-verified source citation pinned to an exact repository snapshot and line span."""

    evidence_id: str
    chunk_id: uuid.UUID
    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    file_path: str
    language: str
    qualified_name: str | None
    start_line: int
    end_line: int
    source_excerpt: str
    github_url: str


@dataclass(frozen=True, slots=True)
class CitationValidationResult:
    """Outcome of server-side verification against retrieved evidence metadata."""

    cleaned_answer: str
    citations: tuple[VerifiedCitation, ...]
    cited_evidence_ids: tuple[str, ...]
    invalid_evidence_ids: tuple[str, ...]
    explicit_abstention: bool
    needs_repair: bool
    is_valid: bool


def extract_evidence_ids(text: str) -> list[str]:
    """Extract cited evidence IDs in order of first appearance from bracketed tags."""
    ordered: list[str] = []
    seen: set[str] = set()
    for match in _CITATION_GROUP_RE.finditer(text):
        group_str = match.group(1)
        for eid in _SINGLE_EID_RE.findall(group_str):
            if eid not in seen:
                seen.add(eid)
                ordered.append(eid)
    return ordered


def strip_invalid_citations(text: str, valid_ids: set[str]) -> str:
    """Remove unknown evidence IDs from bracketed citation groups without corrupting prose."""

    def _replace(match: re.Match[str]) -> str:
        eids = _SINGLE_EID_RE.findall(match.group(1))
        kept = [eid for eid in eids if eid in valid_ids]
        if not kept:
            return ""
        return "[" + ", ".join(kept) + "]"

    cleaned = _CITATION_GROUP_RE.sub(_replace, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" +([.,;:])", r"\1", cleaned)
    return cleaned.strip()


def _verify_evidence_item(
    item: EvidenceItem,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    commit_sha: str,
) -> VerifiedCitation | None:
    chunk = item.chunk
    if chunk.repository_id != repository_id:
        return None
    if chunk.snapshot_id != snapshot_id:
        return None
    if not chunk.file_path or chunk.start_line < 1 or chunk.end_line < chunk.start_line:
        return None
    if not item.github_url.startswith("https://github.com/") or commit_sha not in item.github_url:
        return None
    return VerifiedCitation(
        evidence_id=item.evidence_id,
        chunk_id=chunk.chunk_id,
        snapshot_id=chunk.snapshot_id,
        repository_id=chunk.repository_id,
        commit_sha=commit_sha,
        file_path=chunk.file_path,
        language=chunk.language,
        qualified_name=chunk.qualified_name,
        start_line=chunk.start_line,
        end_line=chunk.end_line,
        source_excerpt=chunk.source_text,
        github_url=item.github_url,
    )


def validate_citations(
    raw_answer: str,
    *,
    context: GroundedContext,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    commit_sha: str,
) -> CitationValidationResult:
    """Validate every returned citation against retrieved chunk identity and snapshot metadata."""
    answer_text = raw_answer.strip()
    explicit_abstention = bool(_INSUFFICIENT_PREFIX_RE.match(answer_text))
    cited_ids = extract_evidence_ids(answer_text)

    valid_citations: list[VerifiedCitation] = []
    valid_id_set: set[str] = set()
    invalid_ids: list[str] = []

    for eid in cited_ids:
        item = context.evidence_by_id.get(eid)
        if item is None:
            invalid_ids.append(eid)
            continue
        verified = _verify_evidence_item(
            item,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
        )
        if verified is None:
            invalid_ids.append(eid)
            continue
        valid_citations.append(verified)
        valid_id_set.add(eid)

    if explicit_abstention:
        cleaned = strip_invalid_citations(answer_text, valid_id_set)
        needs_repair = False
        is_valid = len(invalid_ids) == 0
        return CitationValidationResult(
            cleaned_answer=cleaned,
            citations=tuple(valid_citations),
            cited_evidence_ids=tuple(cited_ids),
            invalid_evidence_ids=tuple(invalid_ids),
            explicit_abstention=True,
            needs_repair=needs_repair,
            is_valid=is_valid,
        )

    # Non-abstention answers MUST have zero invalid citations and at least one verified citation.
    has_invalid = len(invalid_ids) > 0
    missing_citations = len(valid_citations) == 0
    needs_repair = has_invalid or missing_citations
    is_valid = not needs_repair
    cleaned = strip_invalid_citations(answer_text, valid_id_set) if has_invalid else answer_text

    return CitationValidationResult(
        cleaned_answer=cleaned,
        citations=tuple(valid_citations),
        cited_evidence_ids=tuple(cited_ids),
        invalid_evidence_ids=tuple(invalid_ids),
        explicit_abstention=False,
        needs_repair=needs_repair,
        is_valid=is_valid,
    )
