"""Safe repository file discovery, binary exclusion, and size/count limit enforcement."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from repolens_api.core.exceptions import ValidationError

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "vendor",
        "venv",
        ".venv",
        "env",
        ".env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "dist",
        "build",
        "target",
        "out",
        ".next",
        ".nuxt",
        ".turbo",
        "coverage",
        "htmlcov",
        ".idea",
        ".vscode",
    }
)

EXCLUDED_FILE_NAMES = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "go.sum",
        "composer.lock",
        "Gemfile.lock",
    }
)

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".avif",
        ".svgz",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".a",
        ".lib",
        ".o",
        ".obj",
        ".class",
        ".jar",
        ".war",
        ".pyc",
        ".pyo",
        ".pyd",
        ".wasm",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".eot",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".webm",
        ".mov",
        ".avi",
        ".sqlite",
        ".db",
        ".bin",
        ".dat",
        ".parquet",
        ".feather",
        ".onnx",
        ".pt",
        ".pth",
        ".safetensors",
    }
)

SKIPPED_GENERATED_SUFFIXES = (
    ".min.js",
    ".min.css",
    ".bundle.js",
    ".map",
    ".pb.go",
    "_pb2.py",
    "_pb2_grpc.py",
)


class RepoLimitExceededError(ValidationError):
    """Raised when a repository exceeds configured file count or source volume limits."""

    def __init__(self, message: str, *, code: str = "repo_limit_exceeded") -> None:
        super().__init__(message, code=code)


@dataclass(frozen=True, slots=True)
class DiscoveredFile:
    """Eligible source file discovered inside an isolated repository checkout."""

    relative_path: str
    absolute_path: Path
    size_bytes: int
    content_sha256: str
    line_count: int
    raw_bytes: bytes


@dataclass(frozen=True, slots=True)
class FileDiscoveryResult:
    """Outcome of traversing a repository checkout."""

    eligible_files: list[DiscoveredFile]
    skipped_count: int
    total_indexed_bytes: int


def is_binary_bytes(sample: bytes) -> bool:
    """Detect binary content by NUL byte presence or high ratio of non-text control bytes."""
    if b"\x00" in sample[:8192]:
        return True
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def count_lines(text: str) -> int:
    """Count lines consistently across LF, CRLF, and trailing-newline conventions."""
    if not text:
        return 0
    return len(text.splitlines())


def _is_excluded_file(filename: str) -> bool:
    if filename in EXCLUDED_FILE_NAMES:
        return True
    lower = filename.lower()
    if any(lower.endswith(suffix) for suffix in SKIPPED_GENERATED_SUFFIXES):
        return True
    _, ext = os.path.splitext(lower)
    return ext in BINARY_EXTENSIONS


def get_file_eligibility_fingerprint() -> str:
    """Return a deterministic SHA-256 fingerprint of file/directory eligibility rules."""
    payload = json.dumps(
        {
            "excluded_dirs": sorted(EXCLUDED_DIR_NAMES),
            "excluded_files": sorted(EXCLUDED_FILE_NAMES),
            "binary_extensions": sorted(BINARY_EXTENSIONS),
            "skipped_suffixes": list(SKIPPED_GENERATED_SUFFIXES),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def discover_eligible_files(
    checkout_root: Path,
    *,
    max_file_count: int,
    max_file_size_bytes: int,
    max_total_indexed_bytes: int,
    abort_check: Callable[[], None] | None = None,
) -> FileDiscoveryResult:
    """Safely discover eligible source files inside checkout_root.

    Never follows symlinks, prevents path traversal outside checkout_root,
    excludes dependency/build/binary files, and enforces explicit hard limits.
    """
    resolved_root = checkout_root.resolve()
    eligible: list[DiscoveredFile] = []
    skipped_count = 0
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        if abort_check is not None:
            abort_check()
        current_dir = Path(dirpath)

        # Prune excluded directories and symlinks in deterministic sorted order.
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            candidate_dir = current_dir / dname
            if candidate_dir.is_symlink():
                skipped_count += 1
                continue
            if dname in EXCLUDED_DIR_NAMES or dname.endswith(".egg-info"):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if abort_check is not None:
                abort_check()
            candidate_file = current_dir / fname
            if candidate_file.is_symlink():
                skipped_count += 1
                continue

            resolved_file = candidate_file.resolve()
            if not resolved_file.is_relative_to(resolved_root):
                raise RepoLimitExceededError(
                    f"Path traversal detected outside repository root for '{fname}'.",
                    code="path_traversal_detected",
                )

            if _is_excluded_file(fname):
                skipped_count += 1
                continue

            stat_result = candidate_file.lstat()
            size_bytes = stat_result.st_size
            if size_bytes > max_file_size_bytes:
                skipped_count += 1
                continue

            raw_bytes = candidate_file.read_bytes()
            if is_binary_bytes(raw_bytes):
                skipped_count += 1
                continue

            if len(eligible) >= max_file_count:
                raise RepoLimitExceededError(
                    f"Repository exceeds maximum eligible file count limit ({max_file_count}).",
                    code="max_file_count_exceeded",
                )

            if total_bytes + len(raw_bytes) > max_total_indexed_bytes:
                raise RepoLimitExceededError(
                    "Repository exceeds maximum total indexed source size "
                    f"({max_total_indexed_bytes} bytes).",
                    code="max_indexed_size_exceeded",
                )

            rel_path = candidate_file.relative_to(resolved_root).as_posix()
            text = raw_bytes.decode("utf-8")
            content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            eligible.append(
                DiscoveredFile(
                    relative_path=rel_path,
                    absolute_path=resolved_file,
                    size_bytes=len(raw_bytes),
                    content_sha256=content_sha256,
                    line_count=count_lines(text),
                    raw_bytes=raw_bytes,
                )
            )
            total_bytes += len(raw_bytes)

    return FileDiscoveryResult(
        eligible_files=eligible,
        skipped_count=skipped_count,
        total_indexed_bytes=total_bytes,
    )
