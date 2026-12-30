"""Reproducible Phase 2 indexing & AST-vs-baseline chunking benchmark harness.

Measures cold-clone, file discovery, Tree-sitter AST parsing + chunking,
PostgreSQL transactional persistence, peak memory (tracemalloc), repeat-run
consistency, and AST-aware vs deterministic fixed-size chunking quality.

Usage (from repository root):
    backend/.venv/Scripts/python.exe benchmarks/run_phase2_benchmark.py --runs 3
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import platform
import statistics
import subprocess
import sys
import time
import tracemalloc
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Ensure backend/src is importable when executed directly from repository root.
REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from sqlalchemy import text  # noqa: E402

from repolens_api.core.config import Settings  # noqa: E402
from repolens_api.db.base import utcnow  # noqa: E402
from repolens_api.db.repository_store import (  # noqa: E402
    ChunkPersistInput,
    FilePersistInput,
    SymbolPersistInput,
    publish_snapshot_atomically,
    upsert_repository,
)
from repolens_api.db.session import Database  # noqa: E402
from repolens_api.indexing import (  # noqa: E402
    ChunkConfig,
    chunk_fixed_size_baseline,
    chunk_parsed_file,
    detect_language,
    is_ast_supported,
    parse_source_bytes,
)
from repolens_api.ingestion import (  # noqa: E402
    discover_eligible_files,
    isolated_temp_workspace,
    validate_github_url,
    verify_public_github_destination,
)
from repolens_api.ingestion.git_cloner import build_git_env, measure_directory_size_bytes  # noqa: E402

ELIGIBLE_DECLARATION_TYPES = frozenset(
    {
        "function",
        "async_function",
        "method",
        "async_method",
        "class",
        "interface",
        "struct",
        "type_alias",
        "enum",
    }
)


@dataclass(frozen=True, slots=True)
class ReferenceRepoSpec:
    """Pinned public reference repository evaluated by the benchmark."""

    size_tier: str
    url: str
    commit_sha: str
    branch_or_ref: str
    license_name: str
    primary_language: str


DEFAULT_REPOS: tuple[ReferenceRepoSpec, ...] = (
    ReferenceRepoSpec(
        size_tier="small",
        url="https://github.com/gin-gonic/gin",
        commit_sha="83c3daf63456e7c05774e27678c345cad2f11a8d",
        branch_or_ref="master",
        license_name="MIT",
        primary_language="go",
    ),
    ReferenceRepoSpec(
        size_tier="medium",
        url="https://github.com/pallets/click",
        commit_sha="fb0a8e1a6283e5267478120a6cc0a01909fff3b0",
        branch_or_ref="main",
        license_name="BSD-3-Clause",
        primary_language="python",
    ),
    ReferenceRepoSpec(
        size_tier="larger",
        url="https://github.com/colinhacks/zod",
        commit_sha="43ef1883df72bf73116cd49c5f9e5be057a6ced1",
        branch_or_ref="main",
        license_name="MIT",
        primary_language="typescript",
    ),
)


def _shallow_clone_pinned_commit(
    *,
    clone_url: str,
    commit_sha: str,
    workspace: Path,
    timeout_seconds: float,
) -> tuple[Path, float, int]:
    """Perform an isolated shallow fetch of an exact commit SHA without executing hooks."""
    verify_public_github_destination(clone_url)
    checkout_dir = workspace / "repo"
    checkout_dir.mkdir(parents=True, exist_ok=True)
    empty_hooks_dir = workspace / "empty-hooks"
    empty_hooks_dir.mkdir(parents=True, exist_ok=True)

    env = build_git_env(allowed_protocols="https")
    common_cfg = [
        "-c",
        f"core.hooksPath={empty_hooks_dir}",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "http.followRedirects=false",
        "-c",
        "credential.helper=",
        "-c",
        "protocol.file.allow=never",
    ]
    started = time.perf_counter()
    subprocess.run(
        ["git", *common_cfg, "init", "-q", str(checkout_dir)],
        env=env,
        timeout=30,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(checkout_dir), *common_cfg, "remote", "add", "origin", clone_url],
        env=env,
        timeout=15,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout_dir),
            *common_cfg,
            "fetch",
            "--depth",
            "1",
            "--no-tags",
            "origin",
            commit_sha,
        ],
        env=env,
        timeout=timeout_seconds,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(checkout_dir), *common_cfg, "checkout", "-q", "--detach", "FETCH_HEAD"],
        env=env,
        timeout=30,
        check=True,
        capture_output=True,
    )
    head_sha = subprocess.run(
        ["git", "-C", str(checkout_dir), "rev-parse", "HEAD"],
        env=env,
        timeout=15,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if head_sha != commit_sha:
        raise RuntimeError(f"Expected commit {commit_sha}, got {head_sha}")

    clone_ms = (time.perf_counter() - started) * 1000.0
    checkout_bytes = measure_directory_size_bytes(checkout_dir)
    return checkout_dir, clone_ms, checkout_bytes


def _percentile(values: list[int], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * q)))
    return float(ordered[idx])


def _get_peak_process_rss_mib() -> float:
    """Return peak process resident set size (MiB) via OS APIs (Windows & POSIX)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return round(counters.PeakWorkingSetSize / (1024 * 1024), 3)
        return 0.0

    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF)
    # Linux ru_maxrss is in KiB; macOS is in bytes.
    divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
    return round(usage.ru_maxrss / divisor, 3)


def _evaluate_chunking_comparison(
    *,
    eligible_files: list[Any],
    chunk_config: ChunkConfig,
) -> dict[str, Any]:
    """Compare AST-aware chunking vs fixed-size sliding-window baseline on identical inputs.

    Pre-defined eligibility rules:
    - Eligible declarations: AST-extracted declarations in ELIGIBLE_DECLARATION_TYPES whose
      UTF-8 character length is <= chunk_config.max_chars (1800 chars).
    - Oversized declarations (> chunk_config.max_chars): counted separately because no fixed
      1800-char window can preserve them unsplit; AST chunking splits them along AST child
      statements/methods instead of mid-token character offsets.
    """
    ast_total_ms = 0.0
    baseline_total_ms = 0.0

    eligible_decl_count = 0
    oversized_decl_count = 0
    non_eligible_symbols_count = 0
    ast_preserved_decls = 0
    baseline_preserved_decls = 0

    ast_interior_boundaries = 0
    ast_split_inside_decl = 0
    baseline_interior_boundaries = 0
    baseline_split_inside_decl = 0

    ast_chunk_sizes: list[int] = []
    baseline_chunk_sizes: list[int] = []

    for f in eligible_files:
        lang = detect_language(f.relative_path)
        if not is_ast_supported(lang):
            continue
        parsed = parse_source_bytes(f.raw_bytes, language=lang)
        file_len = len(f.raw_bytes)

        t0 = time.perf_counter()
        ast_chunks = chunk_parsed_file(
            file_path=f.relative_path,
            source_bytes=f.raw_bytes,
            parsed=parsed,
            commit_sha="benchmark",
            config=chunk_config,
        )
        ast_total_ms += (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        base_spans = chunk_fixed_size_baseline(
            f.raw_bytes,
            max_chars=chunk_config.max_chars,
            overlap_chars=chunk_config.overlap_chars,
        )
        baseline_total_ms += (time.perf_counter() - t1) * 1000.0

        ast_spans = [(c.start_byte, c.end_byte) for c in ast_chunks]
        ast_chunk_sizes.extend(c.char_count for c in ast_chunks)
        for s_b, e_b in base_spans:
            baseline_chunk_sizes.append(len(f.raw_bytes[s_b:e_b].decode("utf-8", errors="replace")))

        decls = [s for s in parsed.symbols if s.symbol_type in ELIGIBLE_DECLARATION_TYPES]
        non_eligible_symbols_count += len(parsed.symbols) - len(decls)
        eligible_spans: list[tuple[int, int]] = []
        for d in decls:
            d_chars = len(f.raw_bytes[d.start_byte : d.end_byte].decode("utf-8", errors="replace"))
            if d_chars > chunk_config.max_chars:
                oversized_decl_count += 1
                continue
            eligible_decl_count += 1
            eligible_spans.append((d.start_byte, d.end_byte))
            if any(cs <= d.start_byte and ce >= d.end_byte for cs, ce in ast_spans):
                ast_preserved_decls += 1
            if any(cs <= d.start_byte and ce >= d.end_byte for cs, ce in base_spans):
                baseline_preserved_decls += 1

        for cs, ce in ast_spans:
            for boundary in (cs, ce):
                if 0 < boundary < file_len:
                    ast_interior_boundaries += 1
                    if any(ds < boundary < de for ds, de in eligible_spans):
                        ast_split_inside_decl += 1

        for cs, ce in base_spans:
            for boundary in (cs, ce):
                if 0 < boundary < file_len:
                    baseline_interior_boundaries += 1
                    if any(ds < boundary < de for ds, de in eligible_spans):
                        baseline_split_inside_decl += 1

    all_decl_count = eligible_decl_count + oversized_decl_count
    return {
        "eligibility_rules": {
            "eligible_symbol_types": sorted(ELIGIBLE_DECLARATION_TYPES),
            "max_declaration_chars_for_preservation": chunk_config.max_chars,
            "oversized_declarations_count": oversized_decl_count,
            "eligible_declarations_count": eligible_decl_count,
            "all_declarations_count": all_decl_count,
            "non_eligible_symbols_count": non_eligible_symbols_count,
        },
        "ast_aware": {
            "chunk_count": len(ast_chunk_sizes),
            "preserved_declarations_count": ast_preserved_decls,
            "preserved_declarations_pct": round(
                (ast_preserved_decls / eligible_decl_count * 100.0) if eligible_decl_count else 0.0,
                2,
            ),
            "overall_preserved_declarations_pct": round(
                (ast_preserved_decls / all_decl_count * 100.0) if all_decl_count else 0.0,
                2,
            ),
            "interior_boundaries_count": ast_interior_boundaries,
            "boundaries_inside_decl_pct": round(
                (ast_split_inside_decl / ast_interior_boundaries * 100.0)
                if ast_interior_boundaries
                else 0.0,
                2,
            ),
            "chunk_chars_min": min(ast_chunk_sizes) if ast_chunk_sizes else 0,
            "chunk_chars_median": round(statistics.median(ast_chunk_sizes), 1)
            if ast_chunk_sizes
            else 0.0,
            "chunk_chars_p95": _percentile(ast_chunk_sizes, 0.95),
            "chunk_chars_max": max(ast_chunk_sizes) if ast_chunk_sizes else 0,
            "chunking_time_ms": round(ast_total_ms, 2),
        },
        "fixed_size_baseline": {
            "chunk_count": len(baseline_chunk_sizes),
            "preserved_declarations_count": baseline_preserved_decls,
            "preserved_declarations_pct": round(
                (baseline_preserved_decls / eligible_decl_count * 100.0)
                if eligible_decl_count
                else 0.0,
                2,
            ),
            "overall_preserved_declarations_pct": round(
                (baseline_preserved_decls / all_decl_count * 100.0) if all_decl_count else 0.0,
                2,
            ),
            "interior_boundaries_count": baseline_interior_boundaries,
            "boundaries_inside_decl_pct": round(
                (baseline_split_inside_decl / baseline_interior_boundaries * 100.0)
                if baseline_interior_boundaries
                else 0.0,
                2,
            ),
            "chunk_chars_min": min(baseline_chunk_sizes) if baseline_chunk_sizes else 0,
            "chunk_chars_median": round(statistics.median(baseline_chunk_sizes), 1)
            if baseline_chunk_sizes
            else 0.0,
            "chunk_chars_p95": _percentile(baseline_chunk_sizes, 0.95),
            "chunk_chars_max": max(baseline_chunk_sizes) if baseline_chunk_sizes else 0,
            "chunking_time_ms": round(baseline_total_ms, 2),
        },
    }


def _benchmark_single_repo(
    spec: ReferenceRepoSpec,
    *,
    runs: int,
    settings: Settings,
    db: Database,
    persist_to_db: bool,
) -> dict[str, Any]:
    canonical = validate_github_url(spec.url)
    chunk_cfg = ChunkConfig(
        max_chars=settings.chunk_max_chars,
        min_chars=settings.chunk_min_chars,
        overlap_chars=settings.chunk_overlap_chars,
        parser_config_version=settings.parser_config_version,
    )

    run_records: list[dict[str, Any]] = []
    chunk_signatures_per_run: list[str] = []
    full_output_signatures_per_run: list[str] = []
    comparison_summary: dict[str, Any] | None = None

    for run_idx in range(1, runs + 1):
        with isolated_temp_workspace(settings.temp_workspace_dir) as workspace:
            total_started = time.perf_counter()
            checkout_dir, clone_ms, checkout_bytes = _shallow_clone_pinned_commit(
                clone_url=canonical.clone_url,
                commit_sha=spec.commit_sha,
                workspace=workspace,
                timeout_seconds=settings.clone_timeout_seconds,
            )

            discover_started = time.perf_counter()
            discovery = discover_eligible_files(
                checkout_dir,
                max_file_count=settings.max_file_count,
                max_file_size_bytes=settings.max_file_size_bytes,
                max_total_indexed_bytes=settings.max_total_indexed_bytes,
            )
            discover_ms = (time.perf_counter() - discover_started) * 1000.0

            tracemalloc.start()
            parse_started = time.perf_counter()
            file_inputs: list[FilePersistInput] = []
            chunk_inputs: list[ChunkPersistInput] = []
            symbol_inputs: list[SymbolPersistInput] = []
            parsed_ok = 0
            failed_files = 0
            total_lines = 0

            for f in discovery.eligible_files:
                total_lines += f.line_count
                lang = detect_language(f.relative_path)
                try:
                    parsed = parse_source_bytes(f.raw_bytes, language=lang)
                    chunks = chunk_parsed_file(
                        file_path=f.relative_path,
                        source_bytes=f.raw_bytes,
                        parsed=parsed,
                        commit_sha=spec.commit_sha,
                        config=chunk_cfg,
                    )
                    parsed_ok += 1
                    file_inputs.append(
                        FilePersistInput(
                            path=f.relative_path,
                            language=lang,
                            size_bytes=f.size_bytes,
                            content_sha256=f.content_sha256,
                            line_count=f.line_count,
                            parse_status=parsed.parse_status,
                            parse_error=parsed.parse_error,
                        )
                    )
                    for sym in parsed.symbols:
                        symbol_inputs.append(
                            SymbolPersistInput(
                                file_path=f.relative_path,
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
                    for ch in chunks:
                        chunk_inputs.append(
                            ChunkPersistInput(
                                file_path=f.relative_path,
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
                except Exception as exc:
                    failed_files += 1
                    file_inputs.append(
                        FilePersistInput(
                            path=f.relative_path,
                            language=lang,
                            size_bytes=f.size_bytes,
                            content_sha256=f.content_sha256,
                            line_count=f.line_count,
                            parse_status="failed",
                            parse_error=type(exc).__name__,
                        )
                    )

            parse_chunk_ms = (time.perf_counter() - parse_started) * 1000.0
            _, peak_mem_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peak_rss_mib = _get_peak_process_rss_mib()

            digest = hashlib.sha256(
                "|".join(c.chunk_uid for c in chunk_inputs).encode("utf-8")
            ).hexdigest()
            chunk_signatures_per_run.append(digest)

            full_payload = {
                "files": [asdict(fi) for fi in file_inputs],
                "chunks": [asdict(ci) for ci in chunk_inputs],
                "symbols": [asdict(si) for si in symbol_inputs],
            }
            full_digest = hashlib.sha256(
                json.dumps(full_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            full_output_signatures_per_run.append(full_digest)

            if comparison_summary is None:
                comparison_summary = _evaluate_chunking_comparison(
                    eligible_files=discovery.eligible_files,
                    chunk_config=chunk_cfg,
                )

            persist_ms = 0.0
            if persist_to_db:
                bench_owner = f"bench-{uuid.uuid4().hex[:8]}"
                repo_id: uuid.UUID | None = None
                try:
                    p_start = time.perf_counter()
                    with db.session_scope() as session:
                        repo = upsert_repository(
                            session,
                            canonical_url=f"https://github.com/{bench_owner}/{canonical.name}",
                            owner=bench_owner,
                            name=canonical.name,
                        )
                        repo_id = repo.id
                        publish_snapshot_atomically(
                            session,
                            repository_id=repo.id,
                            commit_sha=spec.commit_sha,
                            branch_or_ref=spec.branch_or_ref,
                            parser_config_version=chunk_cfg.parser_config_version,
                            chunk_config=chunk_cfg.to_dict(),
                            started_at=utcnow(),
                            clone_duration_ms=clone_ms,
                            parse_duration_ms=parse_chunk_ms,
                            persist_started_at=p_start,
                            skipped_file_count=discovery.skipped_count,
                            failed_file_count=failed_files,
                            files=file_inputs,
                            chunks=chunk_inputs,
                            symbols=symbol_inputs,
                        )
                    persist_ms = (time.perf_counter() - p_start) * 1000.0
                finally:
                    if repo_id is not None:
                        with db.session_scope() as session:
                            session.execute(
                                text("DELETE FROM repositories WHERE id = :rid"),
                                {"rid": repo_id},
                            )

            total_ms = (time.perf_counter() - total_started) * 1000.0
            parse_sec = max(parse_chunk_ms / 1000.0, 1e-6)
            total_sec = max(total_ms / 1000.0, 1e-6)
            run_records.append(
                {
                    "run": run_idx,
                    "checkout_size_bytes": checkout_bytes,
                    "eligible_files": len(discovery.eligible_files),
                    "parsed_ok_files": parsed_ok,
                    "skipped_files": discovery.skipped_count,
                    "failed_files": failed_files,
                    "total_lines": total_lines,
                    "total_source_bytes": discovery.total_indexed_bytes,
                    "chunks_generated": len(chunk_inputs),
                    "symbols_extracted": len(symbol_inputs),
                    "clone_ms": round(clone_ms, 2),
                    "discover_ms": round(discover_ms, 2),
                    "parse_and_chunk_ms": round(parse_chunk_ms, 2),
                    "db_persist_ms": round(persist_ms, 2),
                    "total_indexing_ms": round(total_ms, 2),
                    "parse_throughput_files_per_sec": round(parsed_ok / parse_sec, 2),
                    "parse_throughput_bytes_per_sec": round(
                        discovery.total_indexed_bytes / parse_sec, 1
                    ),
                    "parse_throughput_lines_per_sec": round(total_lines / parse_sec, 1),
                    "end_to_end_throughput_files_per_sec": round(parsed_ok / total_sec, 2),
                    "peak_tracemalloc_mib": round(peak_mem_bytes / (1024 * 1024), 3),
                    "peak_process_rss_mib": peak_rss_mib,
                    "chunk_digest": digest,
                    "full_output_digest": full_digest,
                }
            )

    def _med(field: str) -> float:
        return round(float(statistics.median(r[field] for r in run_records)), 2)

    def _stdev(field: str) -> float:
        vals = [float(r[field]) for r in run_records]
        return round(statistics.stdev(vals), 2) if len(vals) > 1 else 0.0

    last = run_records[-1]
    return {
        "repository": asdict(spec),
        "measured_counts": {
            "checkout_size_bytes": last["checkout_size_bytes"],
            "eligible_files": last["eligible_files"],
            "parsed_ok_files": last["parsed_ok_files"],
            "skipped_files": last["skipped_files"],
            "failed_files": last["failed_files"],
            "total_lines": last["total_lines"],
            "total_source_bytes": last["total_source_bytes"],
            "chunks_generated": last["chunks_generated"],
            "symbols_extracted": last["symbols_extracted"],
        },
        "repeat_run_deterministic": len(set(chunk_signatures_per_run)) == 1,
        "repeat_run_full_output_deterministic": len(set(full_output_signatures_per_run)) == 1,
        "summary_median": {
            "clone_ms": _med("clone_ms"),
            "clone_stdev_ms": _stdev("clone_ms"),
            "parse_and_chunk_ms": _med("parse_and_chunk_ms"),
            "parse_and_chunk_stdev_ms": _stdev("parse_and_chunk_ms"),
            "db_persist_ms": _med("db_persist_ms"),
            "db_persist_stdev_ms": _stdev("db_persist_ms"),
            "total_indexing_ms": _med("total_indexing_ms"),
            "total_indexing_stdev_ms": _stdev("total_indexing_ms"),
            "parse_throughput_files_per_sec": _med("parse_throughput_files_per_sec"),
            "parse_throughput_bytes_per_sec": _med("parse_throughput_bytes_per_sec"),
            "parse_throughput_lines_per_sec": _med("parse_throughput_lines_per_sec"),
            "end_to_end_throughput_files_per_sec": _med("end_to_end_throughput_files_per_sec"),
            "peak_tracemalloc_mib": _med("peak_tracemalloc_mib"),
            "peak_process_rss_mib": _med("peak_process_rss_mib"),
        },
        "runs": run_records,
        "ast_vs_fixed_baseline": comparison_summary,
    }


def _collect_environment_metadata(settings: Settings) -> dict[str, Any]:
    deps = [
        "tree-sitter",
        "tree-sitter-python",
        "tree-sitter-javascript",
        "tree-sitter-typescript",
        "tree-sitter-go",
        "sqlalchemy",
        "psycopg",
    ]
    versions: dict[str, str] = {}
    for pkg in deps:
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            versions[pkg] = "not-installed"
    git_ver = subprocess.run(
        ["git", "--version"], capture_output=True, text=True, check=False
    ).stdout.strip()
    return {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "cpu_count": os_cpu_count(),
        "git_version": git_ver,
        "dependencies": versions,
        "parser_config_version": settings.parser_config_version,
        "chunk_max_chars": settings.chunk_max_chars,
        "chunk_min_chars": settings.chunk_min_chars,
        "chunk_overlap_chars": settings.chunk_overlap_chars,
        "memory_scope": (
            "tracemalloc peak Python heap during AST parse+chunk AND OS peak process RSS"
        ),
    }


def os_cpu_count() -> int:
    import os

    return os.cpu_count() or 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Run RepoLens Phase 2 indexing benchmarks.")
    parser.add_argument("--runs", type=int, default=3, help="Measured runs per repository.")
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="Skip PostgreSQL persistence timing (local clone+parse benchmark only).",
    )
    args = parser.parse_args()

    settings = Settings()
    db = Database(
        settings.sqlalchemy_database_url(),
        connect_timeout_seconds=settings.db_connect_timeout_seconds,
    )

    try:
        results = [
            _benchmark_single_repo(
                spec,
                runs=args.runs,
                settings=settings,
                db=db,
                persist_to_db=not args.no_db,
            )
            for spec in DEFAULT_REPOS
        ]
    finally:
        db.dispose()

    out_dir = REPO_ROOT / "benchmarks" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "phase2_indexing_benchmark.json"
    csv_path = out_dir / "phase2_indexing_benchmark.csv"

    payload = {
        "benchmark": "phase-2-repository-indexing",
        "runs_per_repository": args.runs,
        "db_persistence_measured": not args.no_db,
        "environment": _collect_environment_metadata(settings),
        "repositories": results,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.writer(fp)
        writer.writerow(
            [
                "size_tier",
                "repo_url",
                "commit_sha",
                "license",
                "primary_language",
                "eligible_files",
                "parsed_ok_files",
                "skipped_files",
                "failed_files",
                "total_lines",
                "total_source_bytes",
                "chunks_generated",
                "symbols_extracted",
                "median_clone_ms",
                "median_parse_chunk_ms",
                "median_db_persist_ms",
                "median_total_ms",
                "parse_files_per_sec",
                "parse_bytes_per_sec",
                "parse_lines_per_sec",
                "e2e_files_per_sec",
                "peak_tracemalloc_mib",
                "peak_process_rss_mib",
                "eligible_decls",
                "oversized_decls",
                "ast_preserved_eligible_pct",
                "baseline_preserved_eligible_pct",
                "ast_preserved_overall_pct",
                "baseline_preserved_overall_pct",
                "ast_split_inside_decl_pct",
                "baseline_split_inside_decl_pct",
                "chunk_uid_deterministic",
                "full_output_deterministic",
            ]
        )
        for item in results:
            repo_meta = item["repository"]
            counts = item["measured_counts"]
            med = item["summary_median"]
            cmp_data = item["ast_vs_fixed_baseline"]
            rules = cmp_data["eligibility_rules"]
            writer.writerow(
                [
                    repo_meta["size_tier"],
                    repo_meta["url"],
                    repo_meta["commit_sha"],
                    repo_meta["license_name"],
                    repo_meta["primary_language"],
                    counts["eligible_files"],
                    counts["parsed_ok_files"],
                    counts["skipped_files"],
                    counts["failed_files"],
                    counts["total_lines"],
                    counts["total_source_bytes"],
                    counts["chunks_generated"],
                    counts["symbols_extracted"],
                    med["clone_ms"],
                    med["parse_and_chunk_ms"],
                    med["db_persist_ms"],
                    med["total_indexing_ms"],
                    med["parse_throughput_files_per_sec"],
                    med["parse_throughput_bytes_per_sec"],
                    med["parse_throughput_lines_per_sec"],
                    med["end_to_end_throughput_files_per_sec"],
                    med["peak_tracemalloc_mib"],
                    med["peak_process_rss_mib"],
                    rules["eligible_declarations_count"],
                    rules["oversized_declarations_count"],
                    cmp_data["ast_aware"]["preserved_declarations_pct"],
                    cmp_data["fixed_size_baseline"]["preserved_declarations_pct"],
                    cmp_data["ast_aware"]["overall_preserved_declarations_pct"],
                    cmp_data["fixed_size_baseline"]["overall_preserved_declarations_pct"],
                    cmp_data["ast_aware"]["boundaries_inside_decl_pct"],
                    cmp_data["fixed_size_baseline"]["boundaries_inside_decl_pct"],
                    item["repeat_run_deterministic"],
                    item["repeat_run_full_output_deterministic"],
                ]
            )

    print(f"Wrote benchmark results to {json_path} and {csv_path}")


if __name__ == "__main__":
    main()
