"""Isolated, shallow Git cloning with strict argument, size, timeout, and cleanup guards."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from repolens_api.core.exceptions import RepoLensError, ValidationError
from repolens_api.ingestion.file_filter import RepoLimitExceededError
from repolens_api.ingestion.network_guard import verify_public_github_destination
from repolens_api.ingestion.url_validator import CanonicalGitHubRepo, validate_git_ref


class GitCloneError(RepoLensError):
    """Base error raised during Git cloning or commit resolution."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "git_clone_failed",
        retryable: bool = True,
    ) -> None:
        super().__init__(message, code=code, status_code=502)
        self.retryable = retryable


class GitCloneCancelledError(RepoLensError):
    """Raised when cooperative cancellation interrupts cloning."""

    def __init__(self) -> None:
        super().__init__("Indexing job cancelled during repository clone.", code="job_cancelled")


_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


@dataclass(frozen=True, slots=True)
class ClonedRepository:
    """Result of cloning a repository into an isolated temporary workspace."""

    checkout_dir: Path
    commit_sha: str
    resolved_ref: str
    checkout_size_bytes: int
    clone_duration_ms: float
    allow_file_protocol: bool = False
    source_clone_url: str | None = None


@dataclass(frozen=True, slots=True)
class GitDiffEntry:
    """Single file status delta parsed from `git diff --name-status -M -z`."""

    status: str  # A | M | D | R | C | T
    path: str
    old_path: str | None = None


@dataclass(frozen=True, slots=True)
class GitDiffResult:
    """Outcome of verifying commit ancestry and computing Git file diffs."""

    is_ancestor: bool
    history_available: bool
    fallback_reason: str | None = None
    entries: list[GitDiffEntry] = field(default_factory=list)
    added_paths: set[str] = field(default_factory=set)
    modified_paths: set[str] = field(default_factory=set)
    deleted_paths: set[str] = field(default_factory=set)
    renamed_paths: dict[str, str] = field(default_factory=dict)  # new_path -> old_path


def _handle_remove_readonly(
    func: Callable[[str], object],
    path: str,
    _exc_info: object,
) -> None:
    """Clear read-only attributes (common in .git/objects/pack on Windows) during rmtree."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def remove_tree_safely(path: Path) -> None:
    """Recursively remove a temporary workspace directory safely across Windows and Linux."""
    if not path.exists():
        return
    shutil.rmtree(path, onexc=_handle_remove_readonly)


@contextmanager
def isolated_temp_workspace(base_dir: str | None = None) -> Iterator[Path]:
    """Create an isolated temporary directory and guarantee recursive cleanup."""
    parent: Path | None = None
    if base_dir:
        parent = Path(base_dir)
        parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="repolens-ws-", dir=str(parent) if parent else None))
    try:
        yield workspace
    finally:
        remove_tree_safely(workspace)


def build_git_env(
    *,
    allowed_protocols: str = "https",
) -> dict[str, str]:
    """Build a minimal, non-interactive, isolated environment for Git subprocesses."""
    env: dict[str, str] = {}
    for key in ("PATH", "SystemRoot", "COMSPEC", "TEMP", "TMP", "HOME", "LANG", "LC_ALL"):
        if key in os.environ:
            env[key] = os.environ[key]

    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_ALLOW_PROTOCOL": allowed_protocols,
        }
    )
    return env


def build_clone_command(
    *,
    source_url: str,
    target_dir: Path,
    empty_hooks_dir: Path,
    branch_or_ref: str | None = None,
    allow_file_protocol: bool = False,
) -> list[str]:
    """Construct a shell-free argument-list Git clone command with security flags."""
    cmd = [
        "git",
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
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.process=",
        "-c",
        "filter.lfs.required=false",
        "-c",
        f"protocol.file.allow={'always' if allow_file_protocol else 'never'}",
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        "--no-recurse-submodules",
    ]
    if branch_or_ref:
        cmd.extend(["--branch", branch_or_ref])
    cmd.extend(["--", source_url, str(target_dir)])
    return cmd


def measure_directory_size_bytes(root: Path) -> int:
    """Calculate total file size under root without following symlinks."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
        for fname in filenames:
            fpath = current / fname
            if fpath.is_symlink():
                continue
            try:
                total += fpath.lstat().st_size
            except OSError:
                continue
    return total


def _run_cancellable_process(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout_seconds: float,
    cancel_check: Callable[[], bool] | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess without shell interpolation while enforcing timeout and cancellation."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        env=env,
    )
    clone_deadline = time.monotonic() + timeout_seconds
    effective_deadline = (
        min(clone_deadline, deadline_monotonic)
        if deadline_monotonic is not None
        else clone_deadline
    )
    try:
        while True:
            if cancel_check is not None and cancel_check():
                proc.kill()
                proc.wait(timeout=5)
                raise GitCloneCancelledError()

            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=5)
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    raise TimeoutError("Indexing job deadline expired during repository clone.")
                raise GitCloneError(
                    f"Git clone timed out after {timeout_seconds:.1f}s.",
                    code="git_clone_timeout",
                    retryable=True,
                )

            try:
                stdout, stderr = proc.communicate(timeout=min(0.25, remaining))
                return proc.returncode, stdout, stderr
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        raise


def _classify_git_failure(stderr: str) -> GitCloneError:
    lower = stderr.lower()
    sanitized = " ".join(stderr.strip().splitlines()[:4])[:400]
    permanent_markers = (
        "repository not found",
        "not found",
        "could not find remote branch",
        "remote branch",
        "does not appear to be a git repository",
        "authentication failed",
        "could not read username",
    )
    if any(marker in lower for marker in permanent_markers):
        return GitCloneError(
            f"Repository or requested ref could not be cloned: {sanitized}",
            code="repository_or_ref_not_found",
            retryable=False,
        )
    return GitCloneError(
        f"Git clone failed: {sanitized or 'unknown git error'}",
        code="git_clone_failed",
        retryable=True,
    )


def _resolve_git_metadata(checkout_dir: Path, env: dict[str, str]) -> tuple[str, str]:
    sha_proc = subprocess.run(
        ["git", "-C", str(checkout_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        shell=False,
        env=env,
        check=False,
    )
    if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
        raise GitCloneError(
            "Unable to resolve checked-out commit SHA.",
            code="git_rev_parse_failed",
            retryable=False,
        )
    commit_sha = sha_proc.stdout.strip()

    ref_proc = subprocess.run(
        ["git", "-C", str(checkout_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        shell=False,
        env=env,
        check=False,
    )
    resolved_ref = ref_proc.stdout.strip() if ref_proc.returncode == 0 else "HEAD"
    return commit_sha, resolved_ref


class GitCloner:
    """Secure shallow Git cloner enforcing SSRF, timeout, and size guards."""

    def __init__(
        self,
        *,
        clone_timeout_seconds: float = 120.0,
        max_repo_size_bytes: int = 150 * 1024 * 1024,
    ) -> None:
        self.clone_timeout_seconds = clone_timeout_seconds
        self.max_repo_size_bytes = max_repo_size_bytes

    def clone_github_repo(
        self,
        repo: CanonicalGitHubRepo,
        workspace: Path,
        *,
        branch_or_ref: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        deadline_monotonic: float | None = None,
    ) -> ClonedRepository:
        """Clone a validated public GitHub repository into workspace/repo."""
        validated_ref = validate_git_ref(branch_or_ref)
        verify_public_github_destination(repo.clone_url)

        checkout_dir = workspace / "repo"
        empty_hooks_dir = workspace / "empty-hooks"
        empty_hooks_dir.mkdir(parents=True, exist_ok=True)

        env = build_git_env(allowed_protocols="https")
        cmd = build_clone_command(
            source_url=repo.clone_url,
            target_dir=checkout_dir,
            empty_hooks_dir=empty_hooks_dir,
            branch_or_ref=validated_ref,
            allow_file_protocol=False,
        )
        res = self._execute_clone(
            cmd=cmd,
            checkout_dir=checkout_dir,
            env=env,
            requested_ref=validated_ref,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )
        return ClonedRepository(
            checkout_dir=res.checkout_dir,
            commit_sha=res.commit_sha,
            resolved_ref=res.resolved_ref,
            checkout_size_bytes=res.checkout_size_bytes,
            clone_duration_ms=res.clone_duration_ms,
            allow_file_protocol=False,
            source_clone_url=repo.clone_url,
        )

    def clone_local_fixture(
        self,
        fixture_path: Path,
        workspace: Path,
        *,
        branch_or_ref: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        deadline_monotonic: float | None = None,
    ) -> ClonedRepository:
        """Clone a local fixture repository for offline integration tests and benchmarks."""
        if not fixture_path.exists():
            raise ValidationError(
                f"Local fixture repository '{fixture_path}' does not exist.",
                code="fixture_not_found",
            )
        validated_ref = validate_git_ref(branch_or_ref)
        checkout_dir = workspace / "repo"
        empty_hooks_dir = workspace / "empty-hooks"
        empty_hooks_dir.mkdir(parents=True, exist_ok=True)

        env = build_git_env(allowed_protocols="file")
        cmd = build_clone_command(
            source_url=fixture_path.resolve().as_uri(),
            target_dir=checkout_dir,
            empty_hooks_dir=empty_hooks_dir,
            branch_or_ref=validated_ref,
            allow_file_protocol=True,
        )
        res = self._execute_clone(
            cmd=cmd,
            checkout_dir=checkout_dir,
            env=env,
            requested_ref=validated_ref,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )
        return ClonedRepository(
            checkout_dir=res.checkout_dir,
            commit_sha=res.commit_sha,
            resolved_ref=res.resolved_ref,
            checkout_size_bytes=res.checkout_size_bytes,
            clone_duration_ms=res.clone_duration_ms,
            allow_file_protocol=True,
            source_clone_url=None,
        )

    def _execute_clone(
        self,
        *,
        cmd: list[str],
        checkout_dir: Path,
        env: dict[str, str],
        requested_ref: str | None,
        cancel_check: Callable[[], bool] | None,
        deadline_monotonic: float | None = None,
    ) -> ClonedRepository:
        started = time.perf_counter()
        returncode, _stdout, stderr = _run_cancellable_process(
            cmd,
            env=env,
            timeout_seconds=self.clone_timeout_seconds,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )
        if returncode != 0:
            raise _classify_git_failure(stderr)

        checkout_size = measure_directory_size_bytes(checkout_dir)
        if checkout_size > self.max_repo_size_bytes:
            raise RepoLimitExceededError(
                f"Checked-out repository size ({checkout_size} bytes) exceeds limit "
                f"({self.max_repo_size_bytes} bytes).",
                code="max_repo_size_exceeded",
            )

        commit_sha, resolved_branch = _resolve_git_metadata(checkout_dir, env)
        resolved_ref = requested_ref or resolved_branch
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return ClonedRepository(
            checkout_dir=checkout_dir,
            commit_sha=commit_sha,
            resolved_ref=resolved_ref,
            checkout_size_bytes=checkout_size,
            clone_duration_ms=duration_ms,
        )


def _has_local_commit(checkout_dir: Path, commit_sha: str, env: dict[str, str]) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(checkout_dir), "cat-file", "-e", f"{commit_sha}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        shell=False,
        env=env,
        check=False,
    )
    return proc.returncode == 0


def _is_shallow_repo(checkout_dir: Path, env: dict[str, str]) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(checkout_dir), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        shell=False,
        env=env,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def parse_git_diff_name_status_z(raw_output: str) -> list[GitDiffEntry]:
    """Parse NUL-delimited output from `git diff --name-status -M -z`."""
    tokens = raw_output.split("\0")
    entries: list[GitDiffEntry] = []
    idx = 0
    while idx < len(tokens):
        code = tokens[idx]
        idx += 1
        if not code:
            continue
        kind = code[0]
        if kind in {"R", "C"}:
            if idx + 1 >= len(tokens):
                break
            old_path = tokens[idx]
            new_path = tokens[idx + 1]
            idx += 2
            entries.append(GitDiffEntry(status=kind, path=new_path, old_path=old_path))
        else:
            if idx >= len(tokens):
                break
            path = tokens[idx]
            idx += 1
            entries.append(GitDiffEntry(status=kind, path=path))
    return entries


def resolve_remote_branch_head(
    repo: CanonicalGitHubRepo,
    branch: str,
    *,
    timeout_seconds: float = 5.0,
) -> str | None:
    """Query the remote branch head SHA via SSRF-guarded `git ls-remote`; None if unreachable."""
    validated_branch = validate_git_ref(branch)
    if not validated_branch:
        return None
    try:
        verify_public_github_destination(repo.clone_url)
        env = build_git_env(allowed_protocols="https")
        proc = subprocess.run(
            [
                "git",
                "-c",
                "http.followRedirects=false",
                "-c",
                "credential.helper=",
                "-c",
                "protocol.file.allow=never",
                "ls-remote",
                "--heads",
                repo.clone_url,
                f"refs/heads/{validated_branch}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            shell=False,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, RepoLensError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _GIT_SHA_RE.match(parts[0]):
            return parts[0].lower()
    return None


def checkout_target_commit(
    cloned: ClonedRepository,
    *,
    target_commit_sha: str,
    branch_or_ref: str | None = None,
    fetch_depth: int = 50,
    timeout_seconds: float = 60.0,
    max_repo_size_bytes: int = 150 * 1024 * 1024,
    cancel_check: Callable[[], bool] | None = None,
    deadline_monotonic: float | None = None,
) -> ClonedRepository:
    """Ensure checkout_dir sits on the exact `target_commit_sha` rather than a moved branch head."""
    normalized_target = target_commit_sha.strip().lower()
    if not _GIT_SHA_RE.match(normalized_target):
        raise ValidationError(
            "Invalid target commit SHA format.",
            code="invalid_target_commit_sha",
        )
    if cloned.commit_sha.lower() == normalized_target:
        return ClonedRepository(
            checkout_dir=cloned.checkout_dir,
            commit_sha=normalized_target,
            resolved_ref=branch_or_ref or cloned.resolved_ref,
            checkout_size_bytes=cloned.checkout_size_bytes,
            clone_duration_ms=cloned.clone_duration_ms,
            allow_file_protocol=cloned.allow_file_protocol,
            source_clone_url=cloned.source_clone_url,
        )

    env = build_git_env(allowed_protocols="file" if cloned.allow_file_protocol else "https")
    if not _has_local_commit(cloned.checkout_dir, normalized_target, env):
        if not cloned.allow_file_protocol and cloned.source_clone_url:
            verify_public_github_destination(cloned.source_clone_url)
        fetch_sha_cmd = [
            "git",
            "-C",
            str(cloned.checkout_dir),
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            "-c",
            f"protocol.file.allow={'always' if cloned.allow_file_protocol else 'never'}",
            "fetch",
            "--depth=1",
            "--no-tags",
            "origin",
            normalized_target,
        ]
        rc, _out, _err = _run_cancellable_process(
            fetch_sha_cmd,
            env=env,
            timeout_seconds=timeout_seconds,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )
        if rc != 0 or not _has_local_commit(cloned.checkout_dir, normalized_target, env):
            deepen_cmd = [
                "git",
                "-C",
                str(cloned.checkout_dir),
                "-c",
                "http.followRedirects=false",
                "-c",
                "credential.helper=",
                "-c",
                f"protocol.file.allow={'always' if cloned.allow_file_protocol else 'never'}",
                "fetch",
                f"--deepen={max(2, fetch_depth)}",
                "--no-tags",
                "origin",
            ]
            _run_cancellable_process(
                deepen_cmd,
                env=env,
                timeout_seconds=timeout_seconds,
                cancel_check=cancel_check,
                deadline_monotonic=deadline_monotonic,
            )

    if not _has_local_commit(cloned.checkout_dir, normalized_target, env):
        raise GitCloneError(
            f"Target commit '{normalized_target}' could not be resolved from origin.",
            code="target_commit_not_found",
            retryable=False,
        )

    co_proc = subprocess.run(
        ["git", "-C", str(cloned.checkout_dir), "checkout", "--detach", normalized_target],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        env=env,
        check=False,
    )
    if co_proc.returncode != 0:
        raise GitCloneError(
            f"Failed to check out target commit '{normalized_target}'.",
            code="target_commit_checkout_failed",
            retryable=False,
        )

    actual_sha, _ = _resolve_git_metadata(cloned.checkout_dir, env)
    if actual_sha.lower() != normalized_target:
        raise GitCloneError(
            f"Checked-out commit '{actual_sha}' does not match target '{normalized_target}'.",
            code="target_commit_mismatch",
            retryable=False,
        )

    checkout_size = measure_directory_size_bytes(cloned.checkout_dir)
    if checkout_size > max_repo_size_bytes:
        raise RepoLimitExceededError(
            f"Checked-out repository size ({checkout_size} bytes) exceeds limit "
            f"({max_repo_size_bytes} bytes).",
            code="max_repo_size_exceeded",
        )

    return ClonedRepository(
        checkout_dir=cloned.checkout_dir,
        commit_sha=actual_sha.lower(),
        resolved_ref=branch_or_ref or cloned.resolved_ref,
        checkout_size_bytes=checkout_size,
        clone_duration_ms=cloned.clone_duration_ms,
        allow_file_protocol=cloned.allow_file_protocol,
        source_clone_url=cloned.source_clone_url,
    )


def compute_incremental_git_diff(
    checkout_dir: Path,
    *,
    base_commit_sha: str,
    target_commit_sha: str,
    allow_file_protocol: bool = False,
    source_clone_url: str | None = None,
    fetch_depth: int = 50,
    timeout_seconds: float = 60.0,
    cancel_check: Callable[[], bool] | None = None,
    deadline_monotonic: float | None = None,
) -> GitDiffResult:
    """Verify commit ancestry and compute file diff between base and target commits."""
    if not _GIT_SHA_RE.match(base_commit_sha) or not _GIT_SHA_RE.match(target_commit_sha):
        return GitDiffResult(
            is_ancestor=False,
            history_available=False,
            fallback_reason="invalid_commit_sha_for_diff",
        )
    if base_commit_sha == target_commit_sha:
        return GitDiffResult(is_ancestor=True, history_available=True)

    env = build_git_env(allowed_protocols="file" if allow_file_protocol else "https")

    if not _has_local_commit(checkout_dir, base_commit_sha, env):
        if not allow_file_protocol and source_clone_url:
            verify_public_github_destination(source_clone_url)
        fetch_cmd = [
            "git",
            "-C",
            str(checkout_dir),
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            "-c",
            f"protocol.file.allow={'always' if allow_file_protocol else 'never'}",
            "fetch",
            f"--deepen={max(2, fetch_depth)}",
            "--no-tags",
            "origin",
        ]
        rc, _out, _err = _run_cancellable_process(
            fetch_cmd,
            env=env,
            timeout_seconds=timeout_seconds,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )
        if rc != 0:
            return GitDiffResult(
                is_ancestor=False,
                history_available=False,
                fallback_reason="history_unavailable",
            )

    if not _has_local_commit(checkout_dir, base_commit_sha, env):
        # Attempt shallow fetch of base_commit_sha so diverged commits on other refs can be
        # verified by merge-base when a common ancestor lies within fetch_depth.
        fetch_base_cmd = [
            "git",
            "-C",
            str(checkout_dir),
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            "-c",
            f"protocol.file.allow={'always' if allow_file_protocol else 'never'}",
            "fetch",
            f"--depth={max(2, fetch_depth)}",
            "--no-tags",
            "origin",
            base_commit_sha,
        ]
        _run_cancellable_process(
            fetch_base_cmd,
            env=env,
            timeout_seconds=timeout_seconds,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
        )

    if not _has_local_commit(checkout_dir, base_commit_sha, env):
        return GitDiffResult(
            is_ancestor=False,
            history_available=False,
            fallback_reason="history_unavailable",
        )

    anc_proc = subprocess.run(
        [
            "git",
            "-C",
            str(checkout_dir),
            "merge-base",
            "--is-ancestor",
            base_commit_sha,
            target_commit_sha,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        shell=False,
        env=env,
        check=False,
    )
    if anc_proc.returncode == 1:
        mb_proc = subprocess.run(
            [
                "git",
                "-C",
                str(checkout_dir),
                "merge-base",
                base_commit_sha,
                target_commit_sha,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            env=env,
            check=False,
        )
        if mb_proc.returncode == 0 and mb_proc.stdout.strip():
            # Proven common ancestor exists within fetched history, so base is non-ancestor.
            return GitDiffResult(
                is_ancestor=False,
                history_available=True,
                fallback_reason="non_ancestor_commit",
            )
        if _is_shallow_repo(checkout_dir, env):
            return GitDiffResult(
                is_ancestor=False,
                history_available=False,
                fallback_reason="history_unavailable",
            )
        return GitDiffResult(
            is_ancestor=False,
            history_available=True,
            fallback_reason="non_ancestor_commit",
        )
    if anc_proc.returncode != 0:
        return GitDiffResult(
            is_ancestor=False,
            history_available=False,
            fallback_reason="history_unavailable",
        )

    diff_proc = subprocess.run(
        [
            "git",
            "-C",
            str(checkout_dir),
            "diff",
            "--name-status",
            "-M",
            "-z",
            base_commit_sha,
            target_commit_sha,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        env=env,
        check=False,
    )
    if diff_proc.returncode != 0:
        return GitDiffResult(
            is_ancestor=True,
            history_available=False,
            fallback_reason="git_diff_failed",
        )

    entries = parse_git_diff_name_status_z(diff_proc.stdout)
    added: set[str] = set()
    modified: set[str] = set()
    deleted: set[str] = set()
    renamed: dict[str, str] = {}
    for entry in entries:
        if entry.status == "A":
            added.add(entry.path)
        elif entry.status in {"M", "T"}:
            modified.add(entry.path)
        elif entry.status == "D":
            deleted.add(entry.path)
        elif entry.status == "R" and entry.old_path:
            renamed[entry.path] = entry.old_path
        elif entry.status == "C":
            added.add(entry.path)

    return GitDiffResult(
        is_ancestor=True,
        history_available=True,
        entries=entries,
        added_paths=added,
        modified_paths=modified,
        deleted_paths=deleted,
        renamed_paths=renamed,
    )
