"""Server-side citation parsing, provenance validation, and claim-support checks."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Literal

from repolens_api.retrieval.fusion import EvidenceItem, GroundedContext

_CITATION_GROUP_RE = re.compile(r"\[(E\d+(?:\s*,\s*E\d+)*)\]")
_SINGLE_EID_RE = re.compile(r"E\d+")
_INSUFFICIENT_PREFIX_RE = re.compile(r"^\s*INSUFFICIENT_EVIDENCE\s*:", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\[])")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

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
    """Outcome of server-side provenance and claim-level verification."""

    cleaned_answer: str
    citations: tuple[VerifiedCitation, ...]
    cited_evidence_ids: tuple[str, ...]
    invalid_evidence_ids: tuple[str, ...]
    explicit_abstention: bool
    needs_repair: bool
    is_valid: bool
    structural_valid: bool = True
    ungrounded_claim_count: int = 0
    claim_support_ratio: float = 1.0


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


def _assess_claim_citations(
    answer_text: str,
    *,
    valid_id_set: set[str],
) -> tuple[int, int, float]:
    """Count total substantive claims and claims lacking any valid inline [E#] citation."""
    prose = _CODE_FENCE_RE.sub("", answer_text)
    total_claims = 0
    ungrounded = 0

    for raw_line in prose.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Strip leading markdown bullet markers before segmenting sentences.
        stripped = re.sub(r"^([-*+]|\d+\.)\s+", "", stripped)
        for seg in _SENTENCE_SPLIT_RE.split(stripped):
            seg_clean = seg.strip()
            if not seg_clean or seg_clean.endswith(":"):
                continue
            words = _WORD_RE.findall(seg_clean)
            if len(seg_clean) < 24 and len(words) < 4:
                continue
            total_claims += 1
            eids = extract_evidence_ids(seg_clean)
            if not any(eid in valid_id_set for eid in eids):
                ungrounded += 1

    if total_claims == 0:
        return 0, 0, 1.0 if valid_id_set else 0.0
    ratio = round((total_claims - ungrounded) / total_claims, 4)
    return total_claims, ungrounded, ratio


def validate_citations(
    raw_answer: str,
    *,
    context: GroundedContext,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    commit_sha: str,
) -> CitationValidationResult:
    """Validate provenance and sentence-level citation coverage against retrieved evidence."""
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
        structural_valid = len(invalid_ids) == 0
        return CitationValidationResult(
            cleaned_answer=cleaned,
            citations=tuple(valid_citations),
            cited_evidence_ids=tuple(cited_ids),
            invalid_evidence_ids=tuple(invalid_ids),
            explicit_abstention=True,
            needs_repair=False,
            is_valid=structural_valid,
            structural_valid=structural_valid,
            ungrounded_claim_count=0,
            claim_support_ratio=1.0,
        )

    cleaned_for_claims = (
        strip_invalid_citations(answer_text, valid_id_set) if invalid_ids else answer_text
    )
    _total_claims, ungrounded_claims, support_ratio = _assess_claim_citations(
        cleaned_for_claims,
        valid_id_set=valid_id_set,
    )

    has_invalid = len(invalid_ids) > 0
    missing_citations = len(valid_citations) == 0
    has_ungrounded_claims = ungrounded_claims > 0
    structural_valid = (not has_invalid) and (not missing_citations)
    needs_repair = has_invalid or missing_citations or has_ungrounded_claims
    is_valid = not needs_repair

    return CitationValidationResult(
        cleaned_answer=cleaned_for_claims,
        citations=tuple(valid_citations),
        cited_evidence_ids=tuple(cited_ids),
        invalid_evidence_ids=tuple(invalid_ids),
        explicit_abstention=False,
        needs_repair=needs_repair,
        is_valid=is_valid,
        structural_valid=structural_valid,
        ungrounded_claim_count=ungrounded_claims,
        claim_support_ratio=support_ratio,
    )
