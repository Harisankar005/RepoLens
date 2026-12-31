"""Asynchronous repository indexing pipeline with incremental Git diffing and fencing."""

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
from typing import Any, Protocol

from sqlalchemy.orm import Session

from repolens_api.ai.embeddings import (
    EMBEDDING_INPUT_FORMAT_VERSION,
    build_embedding_cache_key,
    format_chunk_for_embedding,
    resolve_document_task_type,
    resolve_max_input_chars,
    settings_embedding_space_version,
)
from repolens_api.core.config import Settings
from repolens_api.core.exceptions import (
    ConflictError,
    RepoLensError,
    StaleAttemptError,
    ValidationError,
)
from repolens_api.db.base import utcnow
from repolens_api.db.embedding_store import (
    ChunkForEmbedding,
    create_embedding_job,
    find_existing_cached_hashes,
    get_snapshot_embedding_state,
)
from repolens_api.db.models import Snapshot
from repolens_api.db.repository_store import (
    BaseSnapshotFileData,
    ChunkPersistInput,
    FilePersistInput,
    SymbolPersistInput,
    cleanup_repository_snapshots,
    complete_no_change_job,
    get_job,
    load_base_snapshot_data,
    mark_job_cancelled,
    mark_job_failed_or_retry,
    publish_snapshot_and_complete_job,
    update_job_progress,
)
from repolens_api.db.session import Database
from repolens_api.graph import (
    FileDependencyHints,
    ParsedFileInput,
    build_snapshot_dependency_graph,
    parse_go_module_path,
)
from repolens_api.graph.ast_hints import DEPENDENCY_EXTRACTOR_VERSION
from repolens_api.indexing import (
    ChunkConfig,
    ExtractedSymbol,
    ParsedAstResult,
    chunk_parsed_file,
    detect_language,
    parse_source_bytes,
)
from repolens_api.indexing.chunker import CHUNKER_RULES_VERSION
from repolens_api.indexing.languages import get_language_rules_fingerprint
from repolens_api.ingestion import (
    CanonicalGitHubRepo,
    ClonedRepository,
    GitCloneCancelledError,
    GitCloneError,
    GitCloner,
    GitDiffResult,
    checkout_target_commit,
    compute_incremental_git_diff,
    discover_eligible_files,
    isolated_temp_workspace,
    validate_git_ref,
    validate_github_url,
)
from repolens_api.ingestion.file_filter import get_file_eligibility_fingerprint

logger = logging.getLogger(__name__)

_MAX_DIFF_PATHS_IN_SUMMARY = 100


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
    indexing_mode: str = "full"
    base_snapshot_id: uuid.UUID | None = None
    followup_embedding_job_id: uuid.UUID | None = None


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


def build_indexing_compatibility_config(settings: Settings) -> dict[str, Any]:
    """Build full indexing compatibility fingerprint stored in snapshot.chunk_config."""
    return {
        "max_chars": settings.chunk_max_chars,
        "min_chars": settings.chunk_min_chars,
        "overlap_chars": settings.chunk_overlap_chars,
        "parser_config_version": settings.parser_config_version,
        "chunker_version": CHUNKER_RULES_VERSION,
        "language_rules_hash": get_language_rules_fingerprint(),
        "file_eligibility_hash": get_file_eligibility_fingerprint(),
        "dependency_extractor_version": DEPENDENCY_EXTRACTOR_VERSION,
        "max_file_count": settings.max_file_count,
        "max_file_size_bytes": settings.max_file_size_bytes,
        "max_total_indexed_bytes": settings.max_total_indexed_bytes,
    }


def _count_reusable_embeddings_impl(
    *,
    db: Database,
    settings: Settings,
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    chunks: list[ChunkPersistInput],
    files: list[FilePersistInput],
) -> int:
    """Count chunks whose exact cache key already exists in compatible chunk_embeddings."""
    if not chunks:
        return 0
    lang_by_path = {f.path: f.language for f in files}
    max_chars = resolve_max_input_chars(settings.embedding_model)
    task_type = resolve_document_task_type(settings.embedding_model)
    chunk_hashes: list[str] = []
    for ch in chunks:
        formatted = format_chunk_for_embedding(
            ChunkForEmbedding(
                chunk_id=snapshot_id,  # unused by format_chunk_for_embedding
                snapshot_id=snapshot_id,
                repository_id=repo_id,
                file_path=ch.file_path,
                language=lang_by_path.get(ch.file_path, "unknown"),
                chunk_type=ch.chunk_type,
                qualified_name=ch.qualified_name,
                start_line=ch.start_line,
                end_line=ch.end_line,
                source_text=ch.source_text,
            ),
            model_name=settings.embedding_model,
            max_input_chars=max_chars,
        )
        chunk_hashes.append(
            build_embedding_cache_key(
                model_name=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                config_version=settings_embedding_space_version(settings),
                input_text=formatted,
                task_type=task_type,
                provider_name=settings.embedding_provider,
                input_format_version=EMBEDDING_INPUT_FORMAT_VERSION,
            )
        )
    with db.session_scope() as session:
        cached = find_existing_cached_hashes(
            session,
            input_hashes=chunk_hashes,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings_embedding_space_version(settings),
        )
    return sum(1 for h in chunk_hashes if h in cached)


def _consume_background_exception(task: asyncio.Task[PipelineExecutionResult]) -> None:
    """Ensure a timed-out background thread wrapper never leaks an unretrieved exception."""
    with contextlib.suppress(BaseException):
        task.exception()


def _reconstruct_parsed_from_base(base_data: BaseSnapshotFileData) -> ParsedAstResult:
    """Rebuild a lightweight ParsedAstResult from persisted base-snapshot symbols."""
    reconstructed_symbols: list[ExtractedSymbol] = []
    for sym in base_data.symbols:
        meta = dict(sym.metadata_json)
        reconstructed_symbols.append(
            ExtractedSymbol(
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
                is_top_level=bool(meta.get("is_top_level", True)),
                has_child_methods=bool(meta.get("has_child_methods", False)),
                metadata=meta,
            )
        )
    return ParsedAstResult(
        language=base_data.file.language,
        parse_status=base_data.file.parse_status,
        parse_error=base_data.file.parse_error,
        symbols=reconstructed_symbols,
        imports=[],
        top_level_units=[],
        ast_tree=None,
    )


class IndexingPipeline:
    """Executes repository ingestion, incremental diffing, AST parsing, and persistence."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        redis_cancel_check: Callable[[uuid.UUID], bool] | None = None,
        clone_strategy: CloneStrategy | None = None,
        schedule_followup_embeddings: bool = False,
    ) -> None:
        self._settings = settings
        self._db = db
        self._redis_cancel_check = redis_cancel_check
        self._cloner = GitCloner(
            clone_timeout_seconds=settings.clone_timeout_seconds,
            max_repo_size_bytes=settings.max_repo_size_bytes,
        )
        self._clone_strategy = clone_strategy
        self._schedule_followup_embeddings = schedule_followup_embeddings

    def _prepare_followup_embedding(
        self,
        session: Session,
        *,
        repo_id: uuid.UUID,
        base_id: uuid.UUID | None,
        snapshot_id: uuid.UUID,
    ) -> uuid.UUID | None:
        """Record follow-up work in the snapshot publication transaction, before retention."""
        settings = self._settings
        if (
            not self._schedule_followup_embeddings
            or not settings.auto_embed_on_incremental
            or base_id is None
            or base_id == snapshot_id
            or not (
                settings.embedding_provider == "deterministic_test" or settings.has_gemini_key()
            )
        ):
            return None
        state = get_snapshot_embedding_state(
            session,
            snapshot_id=base_id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings_embedding_space_version(settings),
        )
        if state is None or state.status not in {"ready", "partial", "in_progress"}:
            return None
        job = create_embedding_job(
            session,
            repository_id=repo_id,
            snapshot_id=snapshot_id,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            config_version=settings_embedding_space_version(settings),
            max_attempts=settings.job_max_attempts,
        )
        return job.id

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
        indexing_mode: str | None = None,
        base_snapshot_id: uuid.UUID | None = None,
        base_commit_sha: str | None = None,
        reused_files: int | None = None,
        reparsed_files: int | None = None,
        reused_chunks: int | None = None,
        recomputed_chunks: int | None = None,
        reused_embeddings: int | None = None,
        fallback_reason: str | None = None,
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
                indexing_mode=indexing_mode,
                base_snapshot_id=base_snapshot_id,
                base_commit_sha=base_commit_sha,
                reused_files=reused_files,
                reparsed_files=reparsed_files,
                reused_chunks=reused_chunks,
                recomputed_chunks=recomputed_chunks,
                reused_embeddings=reused_embeddings,
                fallback_reason=fallback_reason,
            )
        if cancelled or (
            self._redis_cancel_check is not None and self._redis_cancel_check(control.job_id)
        ):
            control.signal_abort("cancelled")
            raise JobCancelledException()

    def _count_reusable_embeddings(
        self,
        *,
        repo_id: uuid.UUID,
        snapshot_id: uuid.UUID,
        chunks: list[ChunkPersistInput],
        files: list[FilePersistInput],
    ) -> int:
        """Count chunks whose exact cache key already exists in compatible chunk_embeddings."""
        return _count_reusable_embeddings_impl(
            db=self._db,
            settings=self._settings,
            repo_id=repo_id,
            snapshot_id=snapshot_id,
            chunks=chunks,
            files=files,
        )

    def _execute_sync(self, control: AttemptControl) -> PipelineExecutionResult:
        started_at = utcnow()
        chunk_cfg = ChunkConfig(
            max_chars=self._settings.chunk_max_chars,
            min_chars=self._settings.chunk_min_chars,
            overlap_chars=self._settings.chunk_overlap_chars,
            parser_config_version=self._settings.parser_config_version,
        )
        compat_cfg = build_indexing_compatibility_config(self._settings)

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
            target_commit_sha = job.target_commit_sha
            requested_mode = job.indexing_mode
            latest_snap_id = job.repository.latest_snapshot_id
            base_snap: Snapshot | None = (
                session.get(Snapshot, latest_snap_id) if latest_snap_id is not None else None
            )
            base_snap_id: uuid.UUID | None = None
            base_commit_sha: str | None = None
            base_parser_ver: str | None = None
            base_chunk_cfg: dict[str, Any] | None = None
            base_scc_computed = False
            base_file_count = 0
            base_chunk_count = 0
            base_symbol_count = 0
            if base_snap is not None and base_snap.status == "completed":
                base_snap_id = base_snap.id
                base_commit_sha = base_snap.commit_sha
                base_parser_ver = base_snap.parser_config_version
                base_chunk_cfg = dict(base_snap.chunk_config)
                base_scc_computed = bool(base_snap.graph_scc_computed)
                base_file_count = base_snap.file_count
                base_chunk_count = base_snap.chunk_count
                base_symbol_count = base_snap.symbol_count

        fallback_reason: str | None = None
        can_try_incremental = False
        chunk_only_keys = (
            "max_chars",
            "min_chars",
            "overlap_chars",
            "parser_config_version",
            "chunker_version",
        )
        if requested_mode == "full":
            fallback_reason = "forced_full"
        elif base_snap_id is None or base_commit_sha is None:
            fallback_reason = "no_previous_snapshot"
        elif base_parser_ver != chunk_cfg.parser_config_version or any(
            (base_chunk_cfg or {}).get(k) != compat_cfg.get(k) for k in chunk_only_keys
        ):
            fallback_reason = "incompatible_chunk_config"
        elif base_chunk_cfg != compat_cfg:
            fallback_reason = "incompatible_indexing_config"
        elif not base_scc_computed:
            fallback_reason = "legacy_base_snapshot_missing_scc"
        else:
            can_try_incremental = True

        try:
            self._update_stage(
                control,
                current_stage="validating",
                base_snapshot_id=base_snap_id,
                base_commit_sha=base_commit_sha,
                fallback_reason=fallback_reason,
            )
            canonical_repo = validate_github_url(canonical_url)
            validated_ref = validate_git_ref(requested_ref)

            with isolated_temp_workspace(self._settings.temp_workspace_dir) as workspace:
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

                if (
                    target_commit_sha is not None
                    and cloned.commit_sha.lower() != target_commit_sha.lower()
                ):
                    cloned = checkout_target_commit(
                        cloned,
                        target_commit_sha=target_commit_sha,
                        branch_or_ref=validated_ref,
                        fetch_depth=self._settings.incremental_git_fetch_depth,
                        timeout_seconds=self._settings.clone_timeout_seconds,
                        max_repo_size_bytes=self._settings.max_repo_size_bytes,
                        cancel_check=_cancel_cb,
                        deadline_monotonic=control.deadline_monotonic,
                    )

                self._raise_if_aborted(control)
                self._update_stage(
                    control,
                    current_stage="diffing" if can_try_incremental else "discovering",
                    resolved_commit_sha=cloned.commit_sha,
                )

                # Fast no-change path when target commit matches compatible base snapshot
                if (
                    can_try_incremental
                    and base_snap_id is not None
                    and base_commit_sha == cloned.commit_sha
                ):
                    with self._db.session_scope() as session:
                        base_data_nc = load_base_snapshot_data(session, snapshot_id=base_snap_id)
                    nc_chunks = [
                        ChunkPersistInput(
                            file_path=bd.file.path,
                            chunk_uid=c.chunk_uid,
                            chunk_index=c.chunk_index,
                            source_text=c.source_text,
                            chunk_type=c.chunk_type,
                            qualified_name=c.qualified_name,
                            start_line=c.start_line,
                            end_line=c.end_line,
                            start_byte=c.start_byte,
                            end_byte=c.end_byte,
                            content_sha256=c.content_sha256,
                            char_count=c.char_count,
                            metadata_json=dict(c.metadata_json),
                        )
                        for bd in base_data_nc.values()
                        for c in bd.chunks
                    ]
                    nc_files = [
                        FilePersistInput(
                            path=bd.file.path,
                            language=bd.file.language,
                            size_bytes=bd.file.size_bytes,
                            content_sha256=bd.file.content_sha256,
                            line_count=bd.file.line_count,
                            parse_status=bd.file.parse_status,
                            parse_error=bd.file.parse_error,
                            dependency_hints_json=bd.file.dependency_hints_json,
                        )
                        for bd in base_data_nc.values()
                    ]
                    reused_emb_nc = self._count_reusable_embeddings(
                        repo_id=repo_id,
                        snapshot_id=base_snap_id,
                        chunks=nc_chunks,
                        files=nc_files,
                    )
                    remaining_ms = max(
                        1, int((control.deadline_monotonic - time.monotonic()) * 1000.0)
                    )
                    with self._db.session_scope() as session:
                        complete_no_change_job(
                            session,
                            job_id=control.job_id,
                            attempt_token=control.attempt_token,
                            base_snapshot_id=base_snap_id,
                            commit_sha=cloned.commit_sha,
                            discovered_files=base_file_count,
                            reused_chunks=base_chunk_count,
                            extracted_symbols=base_symbol_count,
                            reused_embeddings=reused_emb_nc,
                            fallback_reason="no_change_same_commit",
                            statement_timeout_ms=remaining_ms,
                        )
                    return PipelineExecutionResult(
                        job_id=control.job_id,
                        final_status="completed",
                        snapshot_id=base_snap_id,
                        indexing_mode="no_change",
                        base_snapshot_id=base_snap_id,
                    )

                git_diff: GitDiffResult | None = None
                base_data: dict[str, BaseSnapshotFileData] = {}
                if can_try_incremental and base_snap_id is not None and base_commit_sha is not None:
                    git_diff = compute_incremental_git_diff(
                        cloned.checkout_dir,
                        base_commit_sha=base_commit_sha,
                        target_commit_sha=cloned.commit_sha,
                        allow_file_protocol=cloned.allow_file_protocol,
                        source_clone_url=cloned.source_clone_url,
                        fetch_depth=self._settings.incremental_git_fetch_depth,
                        timeout_seconds=self._settings.clone_timeout_seconds,
                        cancel_check=_cancel_cb,
                        deadline_monotonic=control.deadline_monotonic,
                    )
                    if not git_diff.is_ancestor or not git_diff.history_available:
                        can_try_incremental = False
                        fallback_reason = git_diff.fallback_reason or "history_unavailable"
                    else:
                        with self._db.session_scope() as session:
                            base_data = load_base_snapshot_data(session, snapshot_id=base_snap_id)
                        if not base_data and base_file_count > 0:
                            can_try_incremental = False
                            fallback_reason = "base_snapshot_files_unavailable"

                self._raise_if_aborted(control)
                self._update_stage(
                    control,
                    current_stage="discovering",
                    fallback_reason=fallback_reason,
                )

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

                parse_started = time.perf_counter()
                file_inputs: list[FilePersistInput] = []
                chunk_inputs: list[ChunkPersistInput] = []
                symbol_inputs: list[SymbolPersistInput] = []
                parsed_graph_inputs: list[ParsedFileInput] = []
                precomputed_hints: dict[str, FileDependencyHints] = {}
                failed_file_count = 0

                reused_files = 0
                reparsed_files = 0
                reused_chunks = 0
                recomputed_chunks = 0
                reparsed_paths: set[str] = set()

                dirty_paths: set[str] = set()
                if git_diff is not None:
                    dirty_paths = (
                        git_diff.added_paths
                        | git_diff.modified_paths
                        | git_diff.deleted_paths
                        | set(git_diff.renamed_paths.keys())
                    )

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
                    base_entry = (
                        base_data.get(discovered.relative_path) if can_try_incremental else None
                    )
                    can_reuse_file = (
                        can_try_incremental
                        and base_entry is not None
                        and discovered.relative_path not in dirty_paths
                        and base_entry.file.content_sha256 == discovered.content_sha256
                        and base_entry.file.language == language
                        and base_entry.file.parse_status != "failed"
                        and base_entry.file.dependency_hints_json is not None
                    )

                    if can_reuse_file and base_entry is not None:
                        reused_files += 1
                        reconstructed = _reconstruct_parsed_from_base(base_entry)
                        precomputed_hints[discovered.relative_path] = FileDependencyHints.from_dict(
                            base_entry.file.dependency_hints_json or {}
                        )
                        parsed_graph_inputs.append(
                            ParsedFileInput(
                                file_path=discovered.relative_path,
                                language=language,
                                source_bytes=discovered.raw_bytes,
                                parsed=reconstructed,
                            )
                        )
                        file_inputs.append(
                            FilePersistInput(
                                path=discovered.relative_path,
                                language=language,
                                size_bytes=discovered.size_bytes,
                                content_sha256=discovered.content_sha256,
                                line_count=discovered.line_count,
                                parse_status=base_entry.file.parse_status,
                                parse_error=base_entry.file.parse_error,
                                dependency_hints_json=base_entry.file.dependency_hints_json,
                            )
                        )
                        for sym in base_entry.symbols:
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
                                    metadata_json=dict(sym.metadata_json),
                                )
                            )
                        for ch in base_entry.chunks:
                            reused_chunks += 1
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
                                    metadata_json=dict(ch.metadata_json),
                                )
                            )
                    else:
                        reparsed_files += 1
                        reparsed_paths.add(discovered.relative_path)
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
                            for extracted_sym in parsed.symbols:
                                symbol_inputs.append(
                                    SymbolPersistInput(
                                        file_path=discovered.relative_path,
                                        name=extracted_sym.name,
                                        qualified_name=extracted_sym.qualified_name,
                                        symbol_type=extracted_sym.symbol_type,
                                        scope=extracted_sym.scope,
                                        signature=extracted_sym.signature,
                                        docstring=extracted_sym.docstring,
                                        start_line=extracted_sym.start_line,
                                        end_line=extracted_sym.end_line,
                                        start_byte=extracted_sym.start_byte,
                                        end_byte=extracted_sym.end_byte,
                                        metadata_json=dict(extracted_sym.metadata),
                                    )
                                )
                            for gen_chunk in generated_chunks:
                                recomputed_chunks += 1
                                chunk_inputs.append(
                                    ChunkPersistInput(
                                        file_path=discovered.relative_path,
                                        chunk_uid=gen_chunk.chunk_uid,
                                        chunk_index=gen_chunk.chunk_index,
                                        source_text=gen_chunk.source_text,
                                        chunk_type=gen_chunk.chunk_type,
                                        qualified_name=gen_chunk.qualified_name,
                                        start_line=gen_chunk.start_line,
                                        end_line=gen_chunk.end_line,
                                        start_byte=gen_chunk.start_byte,
                                        end_byte=gen_chunk.end_byte,
                                        content_sha256=gen_chunk.content_sha256,
                                        char_count=gen_chunk.char_count,
                                        metadata_json=gen_chunk.metadata,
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
                            reused_files=reused_files,
                            reparsed_files=reparsed_files,
                            reused_chunks=reused_chunks,
                            recomputed_chunks=recomputed_chunks,
                        )

                parse_duration_ms = (time.perf_counter() - parse_started) * 1000.0

                self._update_stage(
                    control,
                    current_stage="building_graph",
                    processed_files=discovered_count,
                    produced_chunks=len(chunk_inputs),
                    extracted_symbols=len(symbol_inputs),
                    reused_files=reused_files,
                    reparsed_files=reparsed_files,
                    reused_chunks=reused_chunks,
                    recomputed_chunks=recomputed_chunks,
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

                graph_started = time.perf_counter()
                graph_result = build_snapshot_dependency_graph(
                    parsed_files=parsed_graph_inputs,
                    go_module_path=go_module_path,
                    abort_check=_graph_abort_check,
                    precomputed_hints=precomputed_hints if can_try_incremental else None,
                )
                graph_recompute_duration_ms = (time.perf_counter() - graph_started) * 1000.0

                # Attach extracted FileDependencyHints JSON to each persisted file for future runs.
                enriched_files = [
                    FilePersistInput(
                        path=f.path,
                        language=f.language,
                        size_bytes=f.size_bytes,
                        content_sha256=f.content_sha256,
                        line_count=f.line_count,
                        parse_status=f.parse_status,
                        parse_error=f.parse_error,
                        dependency_hints_json=(
                            graph_result.hints_by_file[f.path].to_dict()
                            if f.path in graph_result.hints_by_file
                            else f.dependency_hints_json
                        ),
                    )
                    for f in file_inputs
                ]

                diff_summary_json: dict[str, Any] = {}
                effective_mode = "full"
                if can_try_incremental and git_diff is not None:
                    target_paths = {f.path for f in enriched_files}
                    base_paths = set(base_data.keys())
                    renamed_new_to_old = {
                        np: op for np, op in git_diff.renamed_paths.items() if np in target_paths
                    }
                    renamed_old_paths = set(renamed_new_to_old.values())
                    added_list = sorted(
                        p
                        for p in target_paths
                        if p not in base_paths and p not in renamed_new_to_old
                    )
                    deleted_list = sorted(
                        p
                        for p in base_paths
                        if p not in target_paths and p not in renamed_old_paths
                    )
                    modified_list = sorted(p for p in reparsed_paths if p in base_paths)
                    renamed_list = [
                        f"{op} -> {np}" for np, op in sorted(renamed_new_to_old.items())
                    ]
                    if (
                        reparsed_files == 0
                        and not deleted_list
                        and not added_list
                        and not renamed_list
                    ):
                        effective_mode = "no_change"
                    else:
                        effective_mode = "incremental"
                    diff_summary_json = {
                        "base_commit_sha": base_commit_sha,
                        "target_commit_sha": cloned.commit_sha,
                        "added_files": len(added_list),
                        "modified_files": len(modified_list),
                        "deleted_files": len(deleted_list),
                        "renamed_files": len(renamed_list),
                        "unchanged_files": reused_files,
                        "reparsed_files": reparsed_files,
                        "reused_files": reused_files,
                        "reused_chunks": reused_chunks,
                        "recomputed_chunks": recomputed_chunks,
                        "added_paths": added_list[:_MAX_DIFF_PATHS_IN_SUMMARY],
                        "modified_paths": modified_list[:_MAX_DIFF_PATHS_IN_SUMMARY],
                        "deleted_paths": deleted_list[:_MAX_DIFF_PATHS_IN_SUMMARY],
                        "renamed_paths": renamed_list[:_MAX_DIFF_PATHS_IN_SUMMARY],
                    }

                reused_embeddings = self._count_reusable_embeddings(
                    repo_id=repo_id,
                    snapshot_id=base_snap_id or control.job_id,
                    chunks=chunk_inputs,
                    files=enriched_files,
                )

                self._update_stage(
                    control,
                    current_stage="persisting",
                    indexing_mode=effective_mode,
                    processed_files=discovered_count,
                    produced_chunks=len(chunk_inputs),
                    extracted_symbols=len(symbol_inputs),
                    reused_files=reused_files,
                    reparsed_files=reparsed_files,
                    reused_chunks=reused_chunks,
                    recomputed_chunks=recomputed_chunks,
                    reused_embeddings=reused_embeddings,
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
                        chunk_config=compat_cfg,
                        started_at=started_at,
                        clone_duration_ms=cloned.clone_duration_ms,
                        parse_duration_ms=parse_duration_ms,
                        persist_started_at=persist_started,
                        skipped_file_count=discovery.skipped_count,
                        failed_file_count=failed_file_count,
                        files=enriched_files,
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
                        parent_snapshot_id=base_snap_id,
                        base_commit_sha=base_commit_sha,
                        indexing_mode=effective_mode,
                        fallback_reason=fallback_reason,
                        diff_summary_json=diff_summary_json,
                        graph_recompute_duration_ms=graph_recompute_duration_ms,
                        reused_files=reused_files,
                        reparsed_files=reparsed_files,
                        reused_chunks=reused_chunks,
                        recomputed_chunks=recomputed_chunks,
                        reused_embeddings=reused_embeddings,
                    )
                    snapshot_id = snapshot.id
                    followup_embedding_job_id = self._prepare_followup_embedding(
                        session, repo_id=repo_id, base_id=base_snap_id, snapshot_id=snapshot_id
                    )

                # Apply retention policy safely outside the publication transaction.
                try:
                    with self._db.session_scope() as session:
                        cleanup_repository_snapshots(
                            session,
                            repository_id=repo_id,
                            retention_count=self._settings.snapshot_retention_count,
                            max_age_days=self._settings.snapshot_retention_max_age_days,
                        )
                except Exception:
                    logger.warning(
                        "Snapshot retention cleanup failed after publication",
                        extra={"repository_id": str(repo_id), "snapshot_id": str(snapshot_id)},
                    )

            return PipelineExecutionResult(
                job_id=control.job_id,
                final_status="completed",
                snapshot_id=snapshot_id,
                indexing_mode=effective_mode,
                base_snapshot_id=base_snap_id,
                followup_embedding_job_id=followup_embedding_job_id,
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
