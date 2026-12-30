"""Asynchronous repository indexing pipeline stages with attempt-token ownership fencing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import (
    ConflictError,
    RepoLensError,
    StaleAttemptError,
    ValidationError,
)
from repolens_api.db.base import utcnow
from repolens_api.db.repository_store import (
    ChunkPersistInput,
    FilePersistInput,
    SymbolPersistInput,
    get_job,
    mark_job_cancelled,
    mark_job_failed_or_retry,
    publish_snapshot_and_complete_job,
    update_job_progress,
)
from repolens_api.db.session import Database
from repolens_api.graph import (
    ParsedFileInput,
    build_snapshot_dependency_graph,
    parse_go_module_path,
)
from repolens_api.indexing import (
    ChunkConfig,
    chunk_parsed_file,
    detect_language,
    parse_source_bytes,
)
from repolens_api.ingestion import (
    CanonicalGitHubRepo,
    ClonedRepository,
    GitCloneCancelledError,
    GitCloneError,
    GitCloner,
    discover_eligible_files,
    isolated_temp_workspace,
    validate_git_ref,
    validate_github_url,
)

logger = logging.getLogger(__name__)


class CloneStrategy(Protocol):
    """Callable strategy for cloning a validated repository into a workspace."""

    def __call__(
        self,
        repo: CanonicalGitHubRepo,
        workspace: Path,
        branch_or_ref: str | None,
        cancel_check: Callable[[], bool],
    ) -> ClonedRepository: ...


class JobCancelledException(Exception):
    """Internal signal raised when cooperative cancellation is detected."""


@dataclass(slots=True)
class AttemptControl:
    """Shared cancellation and deadline coordination handle for one claimed attempt."""

    job_id: uuid.UUID
    attempt_token: uuid.UUID
    deadline_monotonic: float
    abort_event: threading.Event
    abort_reason: str | None = None

    def signal_abort(self, reason: str) -> None:
        """Signal the executing attempt thread to stop immediately."""
        if self.abort_reason is None:
            self.abort_reason = reason
        self.abort_event.set()

    def is_cancelled(self) -> bool:
        """Return whether this attempt has been signalled to abort."""
        return self.abort_event.is_set()

    def remaining_seconds(self) -> float:
        """Return remaining monotonic seconds before this attempt's hard deadline."""
        return self.deadline_monotonic - time.monotonic()


@dataclass(frozen=True, slots=True)
class PipelineExecutionResult:
    """Outcome summary returned after executing a single indexing job."""

    job_id: uuid.UUID
    final_status: str
    snapshot_id: uuid.UUID | None = None
    error_code: str | None = None


def _sanitize_error(exc: Exception) -> tuple[str, str, bool]:
    """Classify exceptions into (error_code, sanitized_message, retryable)."""
    if isinstance(exc, ValidationError):
        return exc.code, exc.message, False
    if isinstance(exc, GitCloneError):
        return exc.code, exc.message, exc.retryable
    if isinstance(exc, TimeoutError):
        return "job_timeout", "Indexing exceeded the configured processing timeout.", True
    if isinstance(exc, RepoLensError):
        return exc.code, exc.message, False
    return (
        "unexpected_worker_error",
        f"Indexing failed due to an internal worker error ({type(exc).__name__}).",
        True,
    )


def _consume_background_exception(task: asyncio.Task[PipelineExecutionResult]) -> None:
    """Ensure a timed-out background thread wrapper never leaks an unretrieved exception."""
    with contextlib.suppress(BaseException):
        task.exception()


class IndexingPipeline:
    """Executes all Phase 2 repository ingestion, AST parsing, and persistence stages."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        redis_cancel_check: Callable[[uuid.UUID], bool] | None = None,
        clone_strategy: CloneStrategy | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._redis_cancel_check = redis_cancel_check
        self._cloner = GitCloner(
            clone_timeout_seconds=settings.clone_timeout_seconds,
            max_repo_size_bytes=settings.max_repo_size_bytes,
        )
        self._clone_strategy = clone_strategy

    async def execute_claimed_job(
        self,
        job_id: uuid.UUID,
        *,
        attempt_token: uuid.UUID,
        attempt_control: AttemptControl | None = None,
    ) -> PipelineExecutionResult:
        """Run a claimed indexing job with deadline propagation and ownership fencing."""
        control = attempt_control or AttemptControl(
            job_id=job_id,
            attempt_token=attempt_token,
            deadline_monotonic=time.monotonic() + self._settings.job_timeout_seconds,
            abort_event=threading.Event(),
        )
        thread_task = asyncio.create_task(
            asyncio.to_thread(self._execute_sync, control),
            name=f"pipeline-{job_id}-{attempt_token.hex[:8]}",
        )
        try:
            return await asyncio.wait_for(
                asyncio.shield(thread_task),
                timeout=max(0.01, control.deadline_monotonic - time.monotonic()),
            )
        except TimeoutError:
            control.signal_abort("timeout")
            status = "stale"
            with contextlib.suppress(StaleAttemptError):
                status = await self._db.run_in_session(
                    lambda session: mark_job_failed_or_retry(
                        session,
                        job_id=job_id,
                        attempt_token=attempt_token,
                        error_code="job_timeout",
                        error_message=(
                            "Indexing job timed out after "
                            f"{self._settings.job_timeout_seconds:.1f}s."
                        ),
                        retryable=True,
                        backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
                    )
                )
            # Give the thread a bounded window to observe abort_event and clean temp workspace.
            try:
                await asyncio.wait_for(thread_task, timeout=5.0)
            except BaseException:
                thread_task.add_done_callback(_consume_background_exception)
            return PipelineExecutionResult(
                job_id=job_id,
                final_status=status,
                error_code="job_timeout",
            )

    def _raise_if_aborted(self, control: AttemptControl) -> None:
        if control.abort_event.is_set():
            if control.abort_reason == "timeout":
                raise TimeoutError("Indexing job deadline expired.")
            if control.abort_reason == "stale":
                raise StaleAttemptError("Indexing job attempt ownership was lost.")
            raise JobCancelledException()

        if time.monotonic() >= control.deadline_monotonic:
            control.signal_abort("timeout")
            raise TimeoutError("Indexing job deadline expired.")

        if self._redis_cancel_check is not None and self._redis_cancel_check(control.job_id):
            control.signal_abort("cancelled")
            raise JobCancelledException()

    def _is_cancelled(self, control: AttemptControl) -> bool:
        if control.abort_event.is_set():
            return control.abort_reason != "timeout"
        if time.monotonic() >= control.deadline_monotonic:
            return False
        if self._redis_cancel_check is not None and self._redis_cancel_check(control.job_id):
            control.signal_abort("cancelled")
            return True
        with self._db.session_scope() as session:
            job = get_job(session, control.job_id)
            if job is None or job.status != "running" or job.attempt_token != control.attempt_token:
                control.signal_abort("stale")
                return True
            if job.cancel_requested:
                control.signal_abort("cancelled")
                return True
            return False

    def _update_stage(
        self,
        control: AttemptControl,
        *,
        current_stage: str | None = None,
        resolved_commit_sha: str | None = None,
        discovered_files: int | None = None,
        processed_files: int | None = None,
        produced_chunks: int | None = None,
        extracted_symbols: int | None = None,
    ) -> None:
        self._raise_if_aborted(control)
        with self._db.session_scope() as session:
            cancelled = update_job_progress(
                session,
                job_id=control.job_id,
                attempt_token=control.attempt_token,
                current_stage=current_stage,
                resolved_commit_sha=resolved_commit_sha,
                discovered_files=discovered_files,
                processed_files=processed_files,
                produced_chunks=produced_chunks,
                extracted_symbols=extracted_symbols,
            )
        if cancelled or (
            self._redis_cancel_check is not None and self._redis_cancel_check(control.job_id)
        ):
            control.signal_abort("cancelled")
            raise JobCancelledException()

    def _execute_sync(self, control: AttemptControl) -> PipelineExecutionResult:
        started_at = utcnow()
        with self._db.session_scope() as session:
            job = get_job(session, control.job_id)
            if job is None or job.repository is None:
                return PipelineExecutionResult(
                    job_id=control.job_id, final_status="failed", error_code="job_not_found"
                )
            if job.status != "running" or job.attempt_token != control.attempt_token:
                return PipelineExecutionResult(
                    job_id=control.job_id,
                    final_status="stale",
                    error_code="stale_job_attempt",
                )
            repo_id = job.repository_id
            canonical_url = job.repository.canonical_url
            requested_ref = job.requested_ref

        try:
            # Stage 1: Validate & normalize repository request
            self._update_stage(control, current_stage="validating")
            canonical_repo = validate_github_url(canonical_url)
            validated_ref = validate_git_ref(requested_ref)

            with isolated_temp_workspace(self._settings.temp_workspace_dir) as workspace:
                # Stage 4: Clone repository into isolated workspace
                self._update_stage(control, current_stage="cloning")

                def _cancel_cb() -> bool:
                    return self._is_cancelled(control)

                if self._clone_strategy is not None:
                    cloned = self._clone_strategy(
                        canonical_repo, workspace, validated_ref, _cancel_cb
                    )
                else:
                    cloned = self._cloner.clone_github_repo(
                        canonical_repo,
                        workspace,
                        branch_or_ref=validated_ref,
                        cancel_check=_cancel_cb,
                        deadline_monotonic=control.deadline_monotonic,
                    )

                self._raise_if_aborted(control)
                self._update_stage(
                    control,
                    current_stage="discovering",
                    resolved_commit_sha=cloned.commit_sha,
                )

                # Stage 5: Discover eligible files
                discovery = discover_eligible_files(
                    cloned.checkout_dir,
                    max_file_count=self._settings.max_file_count,
                    max_file_size_bytes=self._settings.max_file_size_bytes,
                    max_total_indexed_bytes=self._settings.max_total_indexed_bytes,
                    abort_check=lambda: self._raise_if_aborted(control),
                )
                discovered_count = len(discovery.eligible_files)
                self._update_stage(
                    control,
                    current_stage="parsing",
                    discovered_files=discovered_count,
                    processed_files=0,
                )

                # Stages 6 & 7: Parse source files, extract symbols, generate AST chunks
                parse_started = time.perf_counter()
                chunk_cfg = ChunkConfig(
                    max_chars=self._settings.chunk_max_chars,
                    min_chars=self._settings.chunk_min_chars,
                    overlap_chars=self._settings.chunk_overlap_chars,
                    parser_config_version=self._settings.parser_config_version,
                )
                file_inputs: list[FilePersistInput] = []
                chunk_inputs: list[ChunkPersistInput] = []
                symbol_inputs: list[SymbolPersistInput] = []
                parsed_graph_inputs: list[ParsedFileInput] = []
                failed_file_count = 0

                go_mod_path = cloned.checkout_dir / "go.mod"
                go_module_path = (
                    parse_go_module_path(go_mod_path.read_bytes())
                    if go_mod_path.is_file()
                    else None
                )

                for idx, discovered in enumerate(discovery.eligible_files, start=1):
                    self._raise_if_aborted(control)
                    if time.perf_counter() - parse_started > self._settings.parse_timeout_seconds:
                        raise TimeoutError("AST parsing phase exceeded parse_timeout_seconds.")

                    language = detect_language(discovered.relative_path)
                    try:
                        parsed = parse_source_bytes(discovered.raw_bytes, language=language)
                        generated_chunks = chunk_parsed_file(
                            file_path=discovered.relative_path,
                            source_bytes=discovered.raw_bytes,
                            parsed=parsed,
                            commit_sha=cloned.commit_sha,
                            config=chunk_cfg,
                        )
                        parsed_graph_inputs.append(
                            ParsedFileInput(
                                file_path=discovered.relative_path,
                                language=language,
                                source_bytes=discovered.raw_bytes,
                                parsed=parsed,
                            )
                        )
                        file_inputs.append(
                            FilePersistInput(
                                path=discovered.relative_path,
                                language=language,
                                size_bytes=discovered.size_bytes,
                                content_sha256=discovered.content_sha256,
                                line_count=discovered.line_count,
                                parse_status=parsed.parse_status,
                                parse_error=parsed.parse_error,
                            )
                        )
                        for sym in parsed.symbols:
                            symbol_inputs.append(
                                SymbolPersistInput(
                                    file_path=discovered.relative_path,
                                    name=sym.name,
                                    qualified_name=sym.qualified_name,
                                    symbol_type=sym.symbol_type,
                                    scope=sym.scope,
                                    signature=sym.signature,
                                    docstring=sym.docstring,
                                    start_line=sym.start_line,
                                    end_line=sym.end_line,
                                    start_byte=sym.start_byte,
                                    end_byte=sym.end_byte,
                                    metadata_json=dict(sym.metadata),
                                )
                            )
                        for ch in generated_chunks:
                            chunk_inputs.append(
                                ChunkPersistInput(
                                    file_path=discovered.relative_path,
                                    chunk_uid=ch.chunk_uid,
                                    chunk_index=ch.chunk_index,
                                    source_text=ch.source_text,
                                    chunk_type=ch.chunk_type,
                                    qualified_name=ch.qualified_name,
                                    start_line=ch.start_line,
                                    end_line=ch.end_line,
                                    start_byte=ch.start_byte,
                                    end_byte=ch.end_byte,
                                    content_sha256=ch.content_sha256,
                                    char_count=ch.char_count,
                                    metadata_json=ch.metadata,
                                )
                            )
                    except Exception as file_exc:
                        failed_file_count += 1
                        logger.warning(
                            "Failed to parse source file",
                            extra={
                                "job_id": str(control.job_id),
                                "path": discovered.relative_path,
                                "error_type": type(file_exc).__name__,
                            },
                        )
                        file_inputs.append(
                            FilePersistInput(
                                path=discovered.relative_path,
                                language=language,
                                size_bytes=discovered.size_bytes,
                                content_sha256=discovered.content_sha256,
                                line_count=discovered.line_count,
                                parse_status="failed",
                                parse_error=f"Parsing failed ({type(file_exc).__name__}).",
                            )
                        )

                    if idx % 20 == 0 or idx == discovered_count:
                        stage = "chunking" if idx == discovered_count else "parsing"
                        self._update_stage(
                            control,
                            current_stage=stage,
                            processed_files=idx,
                            produced_chunks=len(chunk_inputs),
                            extracted_symbols=len(symbol_inputs),
                        )

                parse_duration_ms = (time.perf_counter() - parse_started) * 1000.0

                self._update_stage(
                    control,
                    current_stage="building_graph",
                    processed_files=discovered_count,
                    produced_chunks=len(chunk_inputs),
                    extracted_symbols=len(symbol_inputs),
                )
                last_cancel_poll = time.monotonic()

                def _graph_abort_check() -> None:
                    nonlocal last_cancel_poll
                    self._raise_if_aborted(control)
                    now_mono = time.monotonic()
                    if now_mono - last_cancel_poll >= 0.5:
                        last_cancel_poll = now_mono
                        if self._is_cancelled(control):
                            raise JobCancelledException()

                graph_result = build_snapshot_dependency_graph(
                    parsed_files=parsed_graph_inputs,
                    go_module_path=go_module_path,
                    abort_check=_graph_abort_check,
                )

                # Stage 8: Atomic fenced persistence of immutable snapshot & job completion
                self._update_stage(
                    control,
                    current_stage="persisting",
                    processed_files=discovered_count,
                    produced_chunks=len(chunk_inputs),
                    extracted_symbols=len(symbol_inputs),
                )
                self._raise_if_aborted(control)

                remaining_ms = max(1, int((control.deadline_monotonic - time.monotonic()) * 1000.0))
                persist_started = time.perf_counter()
                with self._db.session_scope() as session:
                    snapshot = publish_snapshot_and_complete_job(
                        session,
                        job_id=control.job_id,
                        attempt_token=control.attempt_token,
                        repository_id=repo_id,
                        commit_sha=cloned.commit_sha,
                        branch_or_ref=cloned.resolved_ref,
                        parser_config_version=chunk_cfg.parser_config_version,
                        chunk_config=chunk_cfg.to_dict(),
                        started_at=started_at,
                        clone_duration_ms=cloned.clone_duration_ms,
                        parse_duration_ms=parse_duration_ms,
                        persist_started_at=persist_started,
                        skipped_file_count=discovery.skipped_count,
                        failed_file_count=failed_file_count,
                        files=file_inputs,
                        chunks=chunk_inputs,
                        symbols=symbol_inputs,
                        graph_nodes=graph_result.nodes,
                        graph_edges=graph_result.edges,
                        graph_cycle_count=graph_result.cycle_count,
                        graph_cyclic_node_count=graph_result.cyclic_node_count,
                        graph_file_cycle_count=graph_result.file_cycle_count,
                        graph_symbol_cycle_count=graph_result.symbol_cycle_count,
                        graph_scc_computed=True,
                        statement_timeout_ms=remaining_ms,
                    )
                    snapshot_id = snapshot.id

            # Stage 9: Finalized and temporary workspace cleaned by context manager
            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status="completed",
                snapshot_id=snapshot_id,
            )

        except StaleAttemptError:
            logger.warning(
                "Aborted indexing attempt after losing ownership fence",
                extra={"job_id": str(control.job_id)},
            )
            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status="stale",
                error_code="stale_job_attempt",
            )
        except (JobCancelledException, GitCloneCancelledError):
            with contextlib.suppress(StaleAttemptError), self._db.session_scope() as session:
                mark_job_cancelled(
                    session,
                    job_id=control.job_id,
                    attempt_token=control.attempt_token,
                )
            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status="cancelled",
                error_code="job_cancelled",
            )
        except ConflictError as exc:
            if exc.code == "job_cancelled":
                with contextlib.suppress(StaleAttemptError), self._db.session_scope() as session:
                    mark_job_cancelled(
                        session,
                        job_id=control.job_id,
                        attempt_token=control.attempt_token,
                    )
                return PipelineExecutionResult(
                    job_id=control.job_id,
                    final_status="cancelled",
                    error_code="job_cancelled",
                )
            error_code, error_message, retryable = _sanitize_error(exc)
            next_status = "stale"
            with contextlib.suppress(StaleAttemptError), self._db.session_scope() as session:
                next_status = mark_job_failed_or_retry(
                    session,
                    job_id=control.job_id,
                    attempt_token=control.attempt_token,
                    error_code=error_code,
                    error_message=error_message,
                    retryable=retryable,
                    backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
                )
            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status=next_status,
                error_code=error_code,
            )
        except Exception as exc:
            error_code, error_message, retryable = _sanitize_error(exc)
            logger.warning(
                "Indexing job execution error",
                extra={
                    "job_id": str(control.job_id),
                    "error_code": error_code,
                    "retryable": retryable,
                },
            )
            next_status = "stale"
            with contextlib.suppress(StaleAttemptError), self._db.session_scope() as session:
                next_status = mark_job_failed_or_retry(
                    session,
                    job_id=control.job_id,
                    attempt_token=control.attempt_token,
                    error_code=error_code,
                    error_message=error_message,
                    retryable=retryable,
                    backoff_base_seconds=self._settings.job_retry_backoff_base_seconds,
                )
            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status=next_status,
                error_code=error_code,
            )
