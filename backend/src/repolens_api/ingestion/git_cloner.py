"""Isolated, shallow Git cloning with strict argument, size, timeout, and cleanup guards."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class ClonedRepository:
    """Result of cloning a repository into an isolated temporary workspace."""

    checkout_dir: Path
    commit_sha: str
    resolved_ref: str
    checkout_size_bytes: int
    clone_duration_ms: float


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
        return self._execute_clone(
            cmd=cmd,
            checkout_dir=checkout_dir,
            env=env,
            requested_ref=validated_ref,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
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
        return self._execute_clone(
            cmd=cmd,
            checkout_dir=checkout_dir,
            env=env,
            requested_ref=validated_ref,
            cancel_check=cancel_check,
            deadline_monotonic=deadline_monotonic,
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
