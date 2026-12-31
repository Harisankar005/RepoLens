"""Resumable, attempt-fenced embedding generation pipeline with content-hash deduplication."""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from repolens_api.ai.embeddings import (
    EMBEDDING_INPUT_FORMAT_VERSION,
    EmbeddingDocumentRequest,
    EmbeddingProvider,
    GeminiEmbeddingProvider,
    build_embedding_cache_key,
    build_embedding_provider,
    embedding_request_reserver,
    estimate_embedding_cost_usd,
    estimate_tokens,
    format_chunk_for_embedding,
)
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import (
    BudgetExceededError,
    ConflictError,
    ProviderError,
    RepoLensError,
    StaleAttemptError,
    sanitize_error_message,
)
from repolens_api.db.embedding_store import (
    ChunkForEmbedding,
    EmbeddingPersistRow,
    get_embedding_job,
    list_unembedded_chunks_for_snapshot,
    lookup_cached_embeddings_by_hash,
    mark_embedding_job_cancelled,
    mark_embedding_job_completed,
    mark_embedding_job_failed_or_retry,
    persist_chunk_embeddings_batch,
    reserve_embedding_provider_request,
    update_embedding_job_progress,
)
from repolens_api.db.session import Database
from repolens_api.worker.pipeline import AttemptControl

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EmbeddingJobResult:
    """Outcome summary returned after executing an embedding job attempt."""

    job_id: uuid.UUID
    final_status: str
    embedded_chunks: int
    unique_inputs: int
    cache_hits: int
    provider_requests: int
    total_tokens: int
    estimated_cost_usd: float
    error_code: str | None = None


class EmbeddingPipeline:
    """Executes resumable embedding generation with deduplication, budgets, and fencing."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        redis_cancel_check: Callable[[uuid.UUID], bool] | None = None,
        provider_factory: Callable[[Settings], EmbeddingProvider] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._redis_cancel_check = redis_cancel_check or (lambda _jid: False)
        self._provider_factory = provider_factory or build_embedding_provider

    def _secrets(self) -> tuple[str, ...]:
        if self._settings.gemini_api_key is None:
            return ()
        val = self._settings.gemini_api_key.get_secret_value().strip()
        return (val,) if val else ()

    @staticmethod
    def _check_deadline(attempt_control: AttemptControl | None) -> None:
        if attempt_control is not None and attempt_control.remaining_seconds() <= 0:
            raise ProviderError(
                "Embedding job exceeded attempt execution deadline.",
                code="embedding_job_timeout",
                status_code=504,
                retryable=True,
            )

    async def execute_claimed_job(
        self,
        job_id: uuid.UUID,
        *,
        attempt_token: uuid.UUID,
        attempt_control: AttemptControl | None = None,
    ) -> EmbeddingJobResult:
        """Run one claimed embedding job attempt safely under attempt_token fencing."""
        job = await self._db.run_in_session(lambda session: get_embedding_job(session, job_id))
        if job is None:
            return EmbeddingJobResult(
                job_id=job_id,
                final_status="missing",
                embedded_chunks=0,
                unique_inputs=0,
                cache_hits=0,
                provider_requests=0,
                total_tokens=0,
                estimated_cost_usd=0.0,
                error_code="job_not_found",
            )

        provider_requests = job.provider_requests
        total_tokens = job.total_tokens

        async def reserve_request() -> None:
            nonlocal provider_requests
            self._check_deadline(attempt_control)
            provider_requests = await self._db.run_in_session(
                lambda session: reserve_embedding_provider_request(
                    session,
                    job_id=job_id,
                    attempt_token=attempt_token,
                    max_requests=self._settings.embedding_max_requests_per_job,
                )
            )

        if attempt_control is not None and attempt_control.is_cancelled():
            await self._db.run_in_session(
                lambda session: mark_embedding_job_cancelled(
                    session, job_id=job_id, attempt_token=attempt_token
                )
            )
            return EmbeddingJobResult(
                job_id=job_id,
                final_status="cancelled",
                embedded_chunks=job.embedded_chunks,
                unique_inputs=0,
                cache_hits=0,
                provider_requests=provider_requests,
                total_tokens=total_tokens,
                estimated_cost_usd=estimate_embedding_cost_usd(job.model_name, total_tokens),
            )

        try:
            self._check_deadline(attempt_control)
            provider = self._provider_factory(self._settings)
            if (
                provider.model_name != job.model_name
                or provider.dimensions != job.dimensions
                or provider.config_version != job.config_version
            ):
                raise ConflictError(
                    f"Embedding job '{job_id}' targets ({job.model_name}, {job.dimensions}, "
                    f"{job.config_version}), but worker is configured for ({provider.model_name}, "
                    f"{provider.dimensions}, {provider.config_version}).",
                    code="embedding_model_mismatch",
                )

            total_chunks, missing_chunks = await self._db.run_in_session(
                lambda session: list_unembedded_chunks_for_snapshot(
                    session,
                    snapshot_id=job.snapshot_id,
                    repository_id=job.repository_id,
                    model_name=job.model_name,
                    dimensions=job.dimensions,
                    config_version=job.config_version,
                )
            )

            eligible_chunks = len(missing_chunks)
            if eligible_chunks == 0:
                self._check_deadline(attempt_control)
                await self._db.run_in_session(
                    lambda session: mark_embedding_job_completed(
                        session,
                        job_id=job_id,
                        attempt_token=attempt_token,
                        total_chunks=total_chunks,
                        eligible_chunks=0,
                        unique_inputs=0,
                        cache_hits=0,
                        provider_requests=provider_requests,
                        total_tokens=total_tokens,
                        estimated_cost_usd=estimate_embedding_cost_usd(
                            job.model_name, total_tokens
                        ),
                    )
                )
                return EmbeddingJobResult(
                    job_id=job_id,
                    final_status="completed",
                    embedded_chunks=total_chunks,
                    unique_inputs=0,
                    cache_hits=0,
                    provider_requests=provider_requests,
                    total_tokens=total_tokens,
                    estimated_cost_usd=estimate_embedding_cost_usd(job.model_name, total_tokens),
                )

            # Build canonical embedding inputs and deduplicate within this batch.
            prepared: list[tuple[ChunkForEmbedding, str, str]] = []
            unique_by_hash: dict[str, EmbeddingDocumentRequest] = {}
            for chunk in missing_chunks:
                formatted = format_chunk_for_embedding(
                    chunk,
                    model_name=provider.model_name,
                    max_input_chars=provider.max_input_chars,
                )
                input_hash = build_embedding_cache_key(
                    model_name=provider.model_name,
                    dimensions=provider.dimensions,
                    config_version=provider.config_version,
                    input_text=formatted,
                    task_type=provider.document_task_type,
                    provider_name=provider.provider_name,
                    input_format_version=EMBEDDING_INPUT_FORMAT_VERSION,
                )
                prepared.append((chunk, formatted, input_hash))
                if input_hash not in unique_by_hash:
                    title = f"{chunk.file_path} :: {chunk.qualified_name or 'module'}"
                    unique_by_hash[input_hash] = EmbeddingDocumentRequest(
                        input_hash=input_hash,
                        text=formatted,
                        title=title,
                    )

            unique_hashes = list(unique_by_hash.keys())
            cached_vectors = await self._db.run_in_session(
                lambda session: lookup_cached_embeddings_by_hash(
                    session,
                    input_hashes=unique_hashes,
                    model_name=provider.model_name,
                    dimensions=provider.dimensions,
                    config_version=provider.config_version,
                )
            )

            # Count chunk-level cache hits: both intra-snapshot duplicate content and DB cache hits.
            uncached_requests = [
                req for h, req in unique_by_hash.items() if h not in cached_vectors
            ]
            cache_hits = len(prepared) - len(uncached_requests)
            unique_inputs = len(unique_by_hash)

            # Check request and estimated cost budgets before sending external requests.
            batch_size = max(1, provider.max_batch_size)
            planned_requests = math.ceil(len(uncached_requests) / batch_size)
            planned_tokens = total_tokens + sum(
                estimate_tokens(req.text) for req in uncached_requests
            )
            planned_cost = estimate_embedding_cost_usd(provider.model_name, planned_tokens)

            if provider_requests + planned_requests > self._settings.embedding_max_requests_per_job:
                raise BudgetExceededError(
                    f"Embedding job requires {provider_requests + planned_requests} "
                    "provider requests, exceeding "
                    f"configured cap ({self._settings.embedding_max_requests_per_job}).",
                    code="embedding_request_budget_exceeded",
                )
            if planned_cost > self._settings.embedding_max_estimated_cost_usd_per_job:
                raise BudgetExceededError(
                    f"Estimated embedding cost ${planned_cost:.4f} exceeds configured cap "
                    f"(${self._settings.embedding_max_estimated_cost_usd_per_job:.4f}).",
                    code="embedding_cost_budget_exceeded",
                )

            cancelled = await self._db.run_in_session(
                lambda session: update_embedding_job_progress(
                    session,
                    job_id=job_id,
                    attempt_token=attempt_token,
                    current_stage="embedding",
                    total_chunks=total_chunks,
                    eligible_chunks=eligible_chunks,
                    unique_inputs=unique_inputs,
                    cache_hits=cache_hits,
                )
            )
            if cancelled or self._redis_cancel_check(job_id):
                await self._db.run_in_session(
                    lambda session: mark_embedding_job_cancelled(
                        session, job_id=job_id, attempt_token=attempt_token
                    )
                )
                return EmbeddingJobResult(
                    job_id=job_id,
                    final_status="cancelled",
                    embedded_chunks=job.embedded_chunks,
                    unique_inputs=unique_inputs,
                    cache_hits=cache_hits,
                    provider_requests=provider_requests,
                    total_tokens=total_tokens,
                    estimated_cost_usd=estimate_embedding_cost_usd(job.model_name, total_tokens),
                )

            # First persist any chunks already satisfied from PostgreSQL cache.
            resolved_vectors: dict[str, tuple[tuple[float, ...], int | None]] = dict(cached_vectors)
            cached_rows = [
                EmbeddingPersistRow(
                    chunk_id=chunk.chunk_id,
                    snapshot_id=chunk.snapshot_id,
                    repository_id=chunk.repository_id,
                    model_name=provider.model_name,
                    dimensions=provider.dimensions,
                    config_version=provider.config_version,
                    input_hash=input_hash,
                    vector=resolved_vectors[input_hash][0],
                    token_count=resolved_vectors[input_hash][1],
                )
                for chunk, _fmt, input_hash in prepared
                if input_hash in resolved_vectors
            ]
            if cached_rows:
                self._check_deadline(attempt_control)
                await self._db.run_in_session(
                    lambda session: persist_chunk_embeddings_batch(
                        session,
                        job_id=job_id,
                        attempt_token=attempt_token,
                        rows=cached_rows,
                    )
                )

            # Map uncached input_hash -> list of dependent chunks so we persist incrementally.
            chunks_by_hash: dict[str, list[ChunkForEmbedding]] = {}
            for chunk, _fmt, input_hash in prepared:
                if input_hash not in resolved_vectors:
                    chunks_by_hash.setdefault(input_hash, []).append(chunk)

            # Execute exactly the provider batches used by the budget planner.
            persist_chunk_batch = batch_size
            for start in range(0, len(uncached_requests), persist_chunk_batch):
                if self._redis_cancel_check(job_id) or (
                    attempt_control is not None and attempt_control.is_cancelled()
                ):
                    await self._db.run_in_session(
                        lambda session: mark_embedding_job_cancelled(
                            session, job_id=job_id, attempt_token=attempt_token
                        )
                    )
                    return EmbeddingJobResult(
                        job_id=job_id,
                        final_status="cancelled",
                        embedded_chunks=job.embedded_chunks,
                        unique_inputs=unique_inputs,
                        cache_hits=cache_hits,
                        provider_requests=provider_requests,
                        total_tokens=total_tokens,
                        estimated_cost_usd=estimate_embedding_cost_usd(
                            provider.model_name, total_tokens
                        ),
                    )

                self._check_deadline(attempt_control)
                sub_requests = uncached_requests[start : start + persist_chunk_batch]
                try:
                    async with asyncio.timeout(
                        attempt_control.remaining_seconds() if attempt_control else None
                    ):
                        if isinstance(provider, GeminiEmbeddingProvider):
                            context_token = embedding_request_reserver.set(reserve_request)
                            try:
                                batch_resp = await provider.embed_documents(sub_requests)
                            finally:
                                embedding_request_reserver.reset(context_token)
                        else:
                            await reserve_request()
                            batch_resp = await provider.embed_documents(sub_requests)
                except TimeoutError as exc:
                    raise ProviderError(
                        "Embedding job exceeded attempt execution deadline.",
                        code="embedding_job_timeout",
                        status_code=504,
                        retryable=True,
                    ) from exc
                self._check_deadline(attempt_control)
                if attempt_control is not None and attempt_control.abort_reason == "stale":
                    raise StaleAttemptError("Embedding attempt no longer owns the job.")
                if self._redis_cancel_check(job_id) or (
                    attempt_control is not None and attempt_control.is_cancelled()
                ):
                    await self._db.run_in_session(
                        lambda session: mark_embedding_job_cancelled(
                            session, job_id=job_id, attempt_token=attempt_token
                        )
                    )
                    return EmbeddingJobResult(
                        job_id=job_id,
                        final_status="cancelled",
                        embedded_chunks=job.embedded_chunks,
                        unique_inputs=unique_inputs,
                        cache_hits=cache_hits,
                        provider_requests=provider_requests,
                        total_tokens=total_tokens + batch_resp.total_tokens,
                        estimated_cost_usd=estimate_embedding_cost_usd(
                            provider.model_name, total_tokens + batch_resp.total_tokens
                        ),
                    )

                total_tokens += batch_resp.total_tokens

                rows_to_persist: list[EmbeddingPersistRow] = []
                for req in sub_requests:
                    vec = batch_resp.vectors_by_hash[req.input_hash]
                    per_item_tokens = estimate_tokens(req.text)
                    for chunk in chunks_by_hash.get(req.input_hash, ()):
                        rows_to_persist.append(
                            EmbeddingPersistRow(
                                chunk_id=chunk.chunk_id,
                                snapshot_id=chunk.snapshot_id,
                                repository_id=chunk.repository_id,
                                model_name=provider.model_name,
                                dimensions=provider.dimensions,
                                config_version=provider.config_version,
                                input_hash=req.input_hash,
                                vector=vec,
                                token_count=per_item_tokens,
                            )
                        )

                def _persist_batch(
                    session: Session,
                    batch_rows: list[EmbeddingPersistRow] = rows_to_persist,
                ) -> int:
                    return persist_chunk_embeddings_batch(
                        session,
                        job_id=job_id,
                        attempt_token=attempt_token,
                        rows=batch_rows,
                    )

                self._check_deadline(attempt_control)
                await self._db.run_in_session(_persist_batch)
                running_cost = estimate_embedding_cost_usd(provider.model_name, total_tokens)

                def _update_prog(
                    session: Session,
                    reqs: int = provider_requests,
                    toks: int = total_tokens,
                    cost: float = running_cost,
                ) -> bool:
                    return update_embedding_job_progress(
                        session,
                        job_id=job_id,
                        attempt_token=attempt_token,
                        provider_requests=reqs,
                        total_tokens=toks,
                        estimated_cost_usd=cost,
                    )

                cancelled = await self._db.run_in_session(_update_prog)
                if cancelled:
                    await self._db.run_in_session(
                        lambda session: mark_embedding_job_cancelled(
                            session, job_id=job_id, attempt_token=attempt_token
                        )
                    )
                    return EmbeddingJobResult(
                        job_id=job_id,
                        final_status="cancelled",
                        embedded_chunks=job.embedded_chunks,
                        unique_inputs=unique_inputs,
                        cache_hits=cache_hits,
                        provider_requests=provider_requests,
                        total_tokens=total_tokens,
                        estimated_cost_usd=running_cost,
                    )

            self._check_deadline(attempt_control)
            final_cost = estimate_embedding_cost_usd(provider.model_name, total_tokens)
            await self._db.run_in_session(
                lambda session: mark_embedding_job_completed(
                    session,
                    job_id=job_id,
                    attempt_token=attempt_token,
                    total_chunks=total_chunks,
                    eligible_chunks=eligible_chunks,
                    unique_inputs=unique_inputs,
                    cache_hits=cache_hits,
                    provider_requests=provider_requests,
                    total_tokens=total_tokens,
                    estimated_cost_usd=final_cost,
                )
            )
            return EmbeddingJobResult(
                job_id=job_id,
                final_status="completed",
                embedded_chunks=total_chunks,
                unique_inputs=unique_inputs,
                cache_hits=cache_hits,
                provider_requests=provider_requests,
                total_tokens=total_tokens,
                estimated_cost_usd=final_cost,
            )

        except StaleAttemptError:
            logger.warning(
                "Aborted embedding execution because attempt ownership was lost",
                extra={"job_id": str(job_id), "attempt_token": str(attempt_token)},
            )
            return EmbeddingJobResult(
                job_id=job_id,
                final_status="stale_attempt",
                embedded_chunks=job.embedded_chunks,
                unique_inputs=0,
                cache_hits=0,
                provider_requests=0,
                total_tokens=0,
                estimated_cost_usd=0.0,
                error_code="stale_job_attempt",
            )
        except ProviderError as exc:
            sanitized = sanitize_error_message(exc.message, secrets=self._secrets())
            return await self._record_failure(
                job_id=job_id,
                attempt_token=attempt_token,
                error_code=exc.code,
                error_message=sanitized,
                retryable=exc.retryable,
                provider_requests=provider_requests,
                total_tokens=total_tokens,
            )
        except RepoLensError as exc:
            sanitized = sanitize_error_message(exc.message, secrets=self._secrets())
            return await self._record_failure(
                job_id=job_id,
                attempt_token=attempt_token,
                error_code=exc.code,
                error_message=sanitized,
                retryable=False,
                provider_requests=provider_requests,
                total_tokens=total_tokens,
            )
        except Exception as exc:
            sanitized = sanitize_error_message(str(exc), secrets=self._secrets())
            logger.exception(
                "Unexpected embedding pipeline error",
                extra={"job_id": str(job_id), "error_type": type(exc).__name__},
            )
            return await self._record_failure(
                job_id=job_id,
                attempt_token=attempt_token,
                error_code="unexpected_embedding_error",
                error_message=f"{type(exc).__name__}: {sanitized}",
                retryable=True,
                provider_requests=provider_requests,
                total_tokens=total_tokens,
            )

    async def _record_failure(
        self,
        *,
        job_id: uuid.UUID,
        attempt_token: uuid.UUID,
        error_code: str,
        error_message: str,
        retryable: bool,
        provider_requests: int,
        total_tokens: int,
    ) -> EmbeddingJobResult:
        try:
            final_status = await self._db.run_in_session(
                lambda session: mark_embedding_job_failed_or_retry(
                    session,
                    job_id=job_id,
                    attempt_token=attempt_token,
                    error_code=error_code,
                    error_message=error_message,
                    retryable=retryable,
                    backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
                )
            )
        except StaleAttemptError:
            final_status = "stale_attempt"
        return EmbeddingJobResult(
            job_id=job_id,
            final_status=final_status,
            embedded_chunks=0,
            unique_inputs=0,
            cache_hits=0,
            provider_requests=provider_requests,
            total_tokens=total_tokens,
            estimated_cost_usd=estimate_embedding_cost_usd(
                self._settings.embedding_model, total_tokens
            ),
            error_code=error_code,
        )
