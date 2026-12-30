"""Citation-backed RAG orchestration for synchronous and SSE streaming Q&A."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ValidationError
from repolens_api.db.session import Database
from repolens_api.graph.rag_context import GraphRagContext, fetch_bounded_graph_context
from repolens_api.rag.citations import (
    GroundingStatus,
    VerifiedCitation,
    strip_invalid_citations,
    validate_citations,
)
from repolens_api.rag.generator import GenerationProvider, GenerationUsage
from repolens_api.rag.prompts import (
    SYSTEM_INSTRUCTION,
    build_citation_repair_prompt,
    build_rag_user_prompt,
)
from repolens_api.rag.sufficiency import assess_evidence_sufficiency
from repolens_api.retrieval.fusion import GroundedContext, build_grounded_context
from repolens_api.retrieval.models import RetrievalFilters, RetrievalMode, RetrievalResult
from repolens_api.retrieval.service import HybridRetriever

_MAX_REPAIR_ATTEMPTS = 1


@dataclass(frozen=True, slots=True)
class RagAnswerResult:
    """Verified, grounded answer returned by synchronous RAG Q&A."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    question: str
    answer: str
    insufficient_evidence: bool
    grounding_status: GroundingStatus
    repair_applied: bool
    citations: tuple[VerifiedCitation, ...]
    retrieval: RetrievalResult
    context: GroundedContext
    model_name: str
    usage: GenerationUsage
    generation_ms: float
    total_ms: float
    graph_context_edges_count: int = 0


@dataclass(frozen=True, slots=True)
class RagStreamEvent:
    """Typed SSE event emitted during streaming Q&A."""

    event_type: Literal["retrieval", "delta", "citations", "done", "error"]
    payload: dict[str, Any]


def _serialize_citation(c: VerifiedCitation) -> dict[str, Any]:
    return {
        "evidence_id": c.evidence_id,
        "chunk_id": str(c.chunk_id),
        "snapshot_id": str(c.snapshot_id),
        "repository_id": str(c.repository_id),
        "commit_sha": c.commit_sha,
        "file_path": c.file_path,
        "language": c.language,
        "qualified_name": c.qualified_name,
        "start_line": c.start_line,
        "end_line": c.end_line,
        "source_excerpt": c.source_excerpt,
        "github_url": c.github_url,
    }


def _serialize_retrieved_chunk(
    chunk: Any,
    *,
    evidence_id: str | None = None,
    github_url: str | None = None,
) -> dict[str, Any]:
    return {
        "evidence_id": evidence_id,
        "chunk_id": str(chunk.chunk_id),
        "file_path": chunk.file_path,
        "language": chunk.language,
        "chunk_type": chunk.chunk_type,
        "qualified_name": chunk.qualified_name,
        "start_line": chunk.start_line,
        "end_line": chunk.end_line,
        "dense_rank": chunk.dense_rank,
        "dense_score": chunk.dense_score,
        "lexical_rank": chunk.lexical_rank,
        "lexical_score": chunk.lexical_score,
        "rrf_score": chunk.rrf_score,
        "fused_rank": chunk.fused_rank,
        "retrieval_sources": list(chunk.retrieval_sources),
        "github_url": github_url,
    }


class RagService:
    """Orchestrates retrieval, grounded prompting, citation validation, and streaming."""

    def __init__(
        self,
        *,
        settings: Settings,
        retriever: HybridRetriever,
        generator: GenerationProvider,
        db: Database | None = None,
    ) -> None:
        self._settings = settings
        self._retriever = retriever
        self._generator = generator
        self._db = db

    async def _fetch_graph_context(
        self,
        *,
        snapshot_id: uuid.UUID,
        context: GroundedContext,
    ) -> GraphRagContext | None:
        if self._db is None or self._settings.graph_rag_max_edges <= 0 or not context.items:
            return None
        return await self._db.run_in_session(
            lambda session: fetch_bounded_graph_context(
                session,
                snapshot_id=snapshot_id,
                context=context,
                max_edges=self._settings.graph_rag_max_edges,
                timeout_ms=min(1000, self._settings.graph_query_timeout_ms),
            )
        )

    async def _retrieve_and_build_context(
        self,
        *,
        repository_id: uuid.UUID,
        owner: str,
        name: str,
        canonical_url: str,
        snapshot_id: uuid.UUID,
        commit_sha: str,
        question: str,
        mode: RetrievalMode,
        top_k: int,
        filters: RetrievalFilters | None,
    ) -> tuple[RetrievalResult, GroundedContext]:
        _ = canonical_url
        retrieval = await self._retriever.retrieve(
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            query=question,
            mode=mode,
            top_k=top_k,
            filters=filters,
            query_task="qa",
        )
        context = build_grounded_context(
            retrieval.chunks,
            owner=owner,
            name=name,
            commit_sha=commit_sha,
            token_budget=self._settings.rag_context_token_budget,
        )
        return retrieval, context

    async def _verify_or_repair(
        self,
        *,
        raw_answer: str,
        question: str,
        owner: str,
        name: str,
        canonical_url: str,
        repository_id: uuid.UUID,
        snapshot_id: uuid.UUID,
        commit_sha: str,
        context: GroundedContext,
        usage: GenerationUsage,
    ) -> tuple[str, tuple[VerifiedCitation, ...], bool, GroundingStatus, bool, GenerationUsage]:
        validation = validate_citations(
            raw_answer,
            context=context,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
        )
        repair_applied = False
        total_usage = usage

        if validation.needs_repair and len(context.items) > 0:
            for _ in range(_MAX_REPAIR_ATTEMPTS):
                repair_applied = True
                repair_prompt = build_citation_repair_prompt(
                    question=question,
                    draft_answer=raw_answer,
                    invalid_ids=validation.invalid_evidence_ids,
                    allowed_ids=tuple(item.evidence_id for item in context.items),
                    context=context,
                    owner=owner,
                    name=name,
                    canonical_url=canonical_url,
                    snapshot_id=str(snapshot_id),
                    commit_sha=commit_sha,
                )
                repaired = await self._generator.generate(
                    system_instruction=SYSTEM_INSTRUCTION,
                    user_prompt=repair_prompt,
                )
                total_usage = GenerationUsage(
                    input_tokens=total_usage.input_tokens + repaired.usage.input_tokens,
                    output_tokens=total_usage.output_tokens + repaired.usage.output_tokens,
                    total_tokens=total_usage.total_tokens + repaired.usage.total_tokens,
                    reported_by_provider=(
                        total_usage.reported_by_provider and repaired.usage.reported_by_provider
                    ),
                )
                validation = validate_citations(
                    repaired.text,
                    context=context,
                    repository_id=repository_id,
                    snapshot_id=snapshot_id,
                    commit_sha=commit_sha,
                )
                if validation.is_valid:
                    break

        if validation.explicit_abstention:
            cleaned = validation.cleaned_answer
            return (
                cleaned,
                validation.citations,
                True,
                "insufficient_evidence",
                repair_applied,
                total_usage,
            )

        if not validation.is_valid or len(validation.citations) == 0:
            safe_cleaned = strip_invalid_citations(
                validation.cleaned_answer,
                {c.evidence_id for c in validation.citations},
            )
            fallback_msg = (
                "INSUFFICIENT_EVIDENCE: The model response could not be verified against "
                "valid source citations in the retrieved repository excerpts."
            )
            if safe_cleaned and len(validation.citations) > 0:
                fallback_msg = f"{fallback_msg}\n\nPartial verified notes: {safe_cleaned}"
            return (
                fallback_msg,
                validation.citations,
                True,
                "insufficient_evidence",
                repair_applied,
                total_usage,
            )

        status: GroundingStatus = "repaired_verified" if repair_applied else "verified"
        return (
            validation.cleaned_answer,
            validation.citations,
            False,
            status,
            repair_applied,
            total_usage,
        )

    async def ask(
        self,
        *,
        repository_id: uuid.UUID,
        owner: str,
        name: str,
        canonical_url: str,
        snapshot_id: uuid.UUID,
        commit_sha: str,
        question: str,
        mode: RetrievalMode = "hybrid",
        top_k: int | None = None,
        filters: RetrievalFilters | None = None,
    ) -> RagAnswerResult:
        """Execute retrieval and grounded generation with server-side citation verification."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValidationError("Question must not be empty.", code="empty_question")

        total_started = time.perf_counter()
        resolved_top_k = top_k or self._settings.rag_final_top_k
        retrieval, context = await self._retrieve_and_build_context(
            repository_id=repository_id,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            question=cleaned_question,
            mode=mode,
            top_k=resolved_top_k,
            filters=filters,
        )

        if not context.items:
            total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)
            return RagAnswerResult(
                repository_id=repository_id,
                snapshot_id=snapshot_id,
                commit_sha=commit_sha,
                question=cleaned_question,
                answer=(
                    "INSUFFICIENT_EVIDENCE: No relevant code chunks were retrieved from the "
                    "indexed snapshot to answer this question."
                ),
                insufficient_evidence=True,
                grounding_status="insufficient_evidence",
                repair_applied=False,
                citations=(),
                retrieval=retrieval,
                context=context,
                model_name=self._generator.model_name,
                usage=GenerationUsage(
                    input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    reported_by_provider=False,
                ),
                generation_ms=0.0,
                total_ms=total_ms,
            )

        sufficiency = assess_evidence_sufficiency(
            question=cleaned_question,
            owner=owner,
            name=name,
            chunks=[item.chunk for item in context.items],
        )
        if not sufficiency.sufficient:
            total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)
            return RagAnswerResult(
                repository_id=repository_id,
                snapshot_id=snapshot_id,
                commit_sha=commit_sha,
                question=cleaned_question,
                answer=f"INSUFFICIENT_EVIDENCE: {sufficiency.explanation}",
                insufficient_evidence=True,
                grounding_status="insufficient_evidence",
                repair_applied=False,
                citations=(),
                retrieval=retrieval,
                context=context,
                model_name=self._generator.model_name,
                usage=GenerationUsage(
                    input_tokens=0,
                    output_tokens=0,
                    total_tokens=0,
                    reported_by_provider=False,
                ),
                generation_ms=0.0,
                total_ms=total_ms,
            )

        graph_ctx = await self._fetch_graph_context(snapshot_id=snapshot_id, context=context)
        user_prompt = build_rag_user_prompt(
            question=cleaned_question,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            snapshot_id=str(snapshot_id),
            commit_sha=commit_sha,
            context=context,
            graph_context_block=graph_ctx.prompt_block if graph_ctx else None,
        )
        gen_started = time.perf_counter()
        gen_result = await self._generator.generate(
            system_instruction=SYSTEM_INSTRUCTION,
            user_prompt=user_prompt,
        )
        (
            verified_answer,
            citations,
            insufficient,
            grounding_status,
            repair_applied,
            total_usage,
        ) = await self._verify_or_repair(
            raw_answer=gen_result.text,
            question=cleaned_question,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            context=context,
            usage=gen_result.usage,
        )
        generation_ms = round((time.perf_counter() - gen_started) * 1000.0, 2)
        total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)

        return RagAnswerResult(
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            question=cleaned_question,
            answer=verified_answer,
            insufficient_evidence=insufficient,
            grounding_status=grounding_status,
            repair_applied=repair_applied,
            citations=citations,
            retrieval=retrieval,
            context=context,
            model_name=self._generator.model_name,
            usage=total_usage,
            generation_ms=generation_ms,
            total_ms=total_ms,
            graph_context_edges_count=len(graph_ctx.edges) if graph_ctx else 0,
        )

    async def ask_stream(
        self,
        *,
        repository_id: uuid.UUID,
        owner: str,
        name: str,
        canonical_url: str,
        snapshot_id: uuid.UUID,
        commit_sha: str,
        question: str,
        mode: RetrievalMode = "hybrid",
        top_k: int | None = None,
        filters: RetrievalFilters | None = None,
    ) -> AsyncIterator[RagStreamEvent]:
        """Stream retrieval telemetry, answer deltas, verified citations, and completion status."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValidationError("Question must not be empty.", code="empty_question")

        total_started = time.perf_counter()
        resolved_top_k = top_k or self._settings.rag_final_top_k
        retrieval, context = await self._retrieve_and_build_context(
            repository_id=repository_id,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            question=cleaned_question,
            mode=mode,
            top_k=resolved_top_k,
            filters=filters,
        )

        ev_by_chunk = {item.chunk.chunk_id: item for item in context.items}
        yield RagStreamEvent(
            event_type="retrieval",
            payload={
                "repository_id": str(repository_id),
                "snapshot_id": str(snapshot_id),
                "commit_sha": commit_sha,
                "mode": retrieval.mode,
                "retrieval_ms": retrieval.total_ms,
                "query_embedding_ms": retrieval.query_embedding_ms,
                "dense_db_ms": retrieval.dense_db_ms,
                "lexical_db_ms": retrieval.lexical_db_ms,
                "fusion_ms": retrieval.fusion_ms,
                "chunks": [
                    _serialize_retrieved_chunk(
                        chunk,
                        evidence_id=(
                            ev_by_chunk[chunk.chunk_id].evidence_id
                            if chunk.chunk_id in ev_by_chunk
                            else None
                        ),
                        github_url=(
                            ev_by_chunk[chunk.chunk_id].github_url
                            if chunk.chunk_id in ev_by_chunk
                            else None
                        ),
                    )
                    for chunk in retrieval.chunks
                ],
            },
        )

        if not context.items:
            msg = (
                "INSUFFICIENT_EVIDENCE: No relevant code chunks were retrieved from the "
                "indexed snapshot to answer this question."
            )
            yield RagStreamEvent(event_type="delta", payload={"text": msg})
            yield RagStreamEvent(
                event_type="citations",
                payload={
                    "citations": [],
                    "insufficient_evidence": True,
                    "grounding_status": "insufficient_evidence",
                    "repair_applied": False,
                },
            )
            total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)
            yield RagStreamEvent(
                event_type="done",
                payload={
                    "answer": msg,
                    "insufficient_evidence": True,
                    "grounding_status": "insufficient_evidence",
                    "repair_applied": False,
                    "model_name": self._generator.model_name,
                    "usage": {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "reported_by_provider": False,
                    },
                    "latency_ms": {
                        "retrieval_ms": retrieval.total_ms,
                        "generation_ms": 0.0,
                        "total_ms": total_ms,
                    },
                },
            )
            return

        sufficiency = assess_evidence_sufficiency(
            question=cleaned_question,
            owner=owner,
            name=name,
            chunks=[item.chunk for item in context.items],
        )
        if not sufficiency.sufficient:
            msg = f"INSUFFICIENT_EVIDENCE: {sufficiency.explanation}"
            yield RagStreamEvent(event_type="delta", payload={"text": msg})
            yield RagStreamEvent(
                event_type="citations",
                payload={
                    "citations": [],
                    "insufficient_evidence": True,
                    "grounding_status": "insufficient_evidence",
                    "repair_applied": False,
                },
            )
            total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)
            yield RagStreamEvent(
                event_type="done",
                payload={
                    "answer": msg,
                    "insufficient_evidence": True,
                    "grounding_status": "insufficient_evidence",
                    "repair_applied": False,
                    "model_name": self._generator.model_name,
                    "usage": {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "reported_by_provider": False,
                    },
                    "latency_ms": {
                        "retrieval_ms": retrieval.total_ms,
                        "generation_ms": 0.0,
                        "total_ms": total_ms,
                    },
                },
            )
            return

        graph_ctx = await self._fetch_graph_context(snapshot_id=snapshot_id, context=context)
        user_prompt = build_rag_user_prompt(
            question=cleaned_question,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            snapshot_id=str(snapshot_id),
            commit_sha=commit_sha,
            context=context,
            graph_context_block=graph_ctx.prompt_block if graph_ctx else None,
        )

        gen_started = time.perf_counter()
        raw_parts: list[str] = []
        stream_usage = GenerationUsage(
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            reported_by_provider=False,
        )

        # Buffer unverified model deltas on the server so ungrounded or rejected draft text
        # is never streamed to clients as verified answer content.
        async for chunk in self._generator.stream(
            system_instruction=SYSTEM_INSTRUCTION,
            user_prompt=user_prompt,
        ):
            if chunk.delta_text:
                raw_parts.append(chunk.delta_text)
            if chunk.is_complete and chunk.completed_usage is not None:
                stream_usage = chunk.completed_usage

        raw_answer = "".join(raw_parts)
        (
            verified_answer,
            citations,
            insufficient,
            grounding_status,
            repair_applied,
            total_usage,
        ) = await self._verify_or_repair(
            raw_answer=raw_answer,
            question=cleaned_question,
            owner=owner,
            name=name,
            canonical_url=canonical_url,
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            commit_sha=commit_sha,
            context=context,
            usage=stream_usage,
        )
        generation_ms = round((time.perf_counter() - gen_started) * 1000.0, 2)
        total_ms = round((time.perf_counter() - total_started) * 1000.0, 2)

        # Stream ONLY server-verified output deltas in token-like slices.
        words = verified_answer.split(" ")
        for idx in range(0, len(words), 6):
            segment = " ".join(words[idx : idx + 6])
            suffix = " " if idx + 6 < len(words) else ""
            yield RagStreamEvent(event_type="delta", payload={"text": f"{segment}{suffix}"})

        yield RagStreamEvent(
            event_type="citations",
            payload={
                "citations": [_serialize_citation(c) for c in citations],
                "insufficient_evidence": insufficient,
                "grounding_status": grounding_status,
                "repair_applied": repair_applied,
            },
        )
        yield RagStreamEvent(
            event_type="done",
            payload={
                "answer": verified_answer,
                "insufficient_evidence": insufficient,
                "grounding_status": grounding_status,
                "repair_applied": repair_applied,
                "model_name": self._generator.model_name,
                "usage": {
                    "input_tokens": total_usage.input_tokens,
                    "output_tokens": total_usage.output_tokens,
                    "total_tokens": total_usage.total_tokens,
                    "reported_by_provider": total_usage.reported_by_provider,
                },
                "latency_ms": {
                    "retrieval_ms": retrieval.total_ms,
                    "generation_ms": generation_ms,
                    "total_ms": total_ms,
                },
            },
        )
