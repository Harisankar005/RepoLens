"""Unit tests for URL validation, SSRF protection, Git command construction, and file filtering."""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
from pathlib import Path

import pytest

from repolens_api.core.exceptions import ValidationError
from repolens_api.ingestion import (
    GitCloneCancelledError,
    GitCloneError,
    GitCloner,
    RepoLimitExceededError,
    SsrfBlockedError,
    build_clone_command,
    discover_eligible_files,
    is_public_ip,
    isolated_temp_workspace,
    validate_git_ref,
    validate_github_url,
    verify_public_github_destination,
)


def test_url_normalization_canonicalizes_equivalent_github_urls() -> None:
    urls = [
        "https://github.com/Pallets/Flask",
        "https://github.com/pallets/flask.git",
        "https://github.com/pallets/flask/",
        "https://www.github.com/Pallets/Flask.git/",
    ]
    results = [validate_github_url(u) for u in urls]
    for res in results:
        assert res.owner == "pallets"
        assert res.name == "flask"
        assert res.canonical_url == "https://github.com/pallets/flask"
        assert res.clone_url == "https://github.com/pallets/flask.git"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://github.com/owner/repo",
        "git://github.com/owner/repo.git",
        "ssh://git@github.com/owner/repo.git",
        "file:///tmp/repo",
        "git@github.com:owner/repo.git",
        "/var/repos/myrepo",
        "C:\\repos\\myrepo",
        "https://user:token@github.com/owner/repo",
        "https://token@github.com/owner/repo",
        "https://gitlab.com/owner/repo",
        "https://127.0.0.1/owner/repo",
        "https://169.254.169.254/owner/repo",
        "https://localhost/owner/repo",
        "https://github.com:8443/owner/repo",
        "https://github.com/owner",
        "https://github.com/owner/repo/tree/main",
        "https://github.com/owner/repo?tab=readme",
        "https://github.com/owner/repo#readme",
        "https://github.com/../repo",
        "https://github.com/owner/..",
        "-oProxyCommand=evil",
        "https://github.com/owner/-evil",
    ],
)
def test_url_validator_rejects_unsafe_and_malformed_urls(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        validate_github_url(bad_url)


@pytest.mark.parametrize(
    "good_ref",
    [None, "", "  ", "main", "v1.2.3", "feat/phase-2_indexing", "release-2026.01"],
)
def test_git_ref_validator_accepts_safe_refs(good_ref: str | None) -> None:
    res = validate_git_ref(good_ref)
    if good_ref is None or not good_ref.strip():
        assert res is None
    else:
        assert res == good_ref.strip()


@pytest.mark.parametrize(
    "bad_ref",
    [
        "--upload-pack=evil",
        "-c",
        "main..dev",
        "main@{0}",
        "main~1",
        "main^",
        "main:file",
        "main*",
        "main?",
        "main[0]",
        "main\\evil",
        "/main",
        "main/",
        "main//dev",
        ".hidden",
        "main.lock",
        "bad ref",
    ],
)
def test_git_ref_validator_rejects_unsafe_refs(bad_ref: str) -> None:
    with pytest.raises(ValidationError):
        validate_git_ref(bad_ref)


def test_ssrf_guard_blocks_private_and_loopback_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_public_ip("140.82.121.4") is True
    assert is_public_ip("64:ff9b::87eb:9590") is True
    assert is_public_ip("127.0.0.1") is False
    assert is_public_ip("10.0.0.1") is False
    assert is_public_ip("169.254.169.254") is False
    assert is_public_ip("192.168.1.10") is False
    assert is_public_ip("::1") is False
    assert is_public_ip("::ffff:127.0.0.1") is False
    assert is_public_ip("64:ff9b::7f00:1") is False
    assert is_public_ip("64:ff9b::a9fe:a9fe") is False

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(SsrfBlockedError):
        verify_public_github_destination("https://github.com/owner/repo.git")

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.121.4", 443))],
    )
    verified = verify_public_github_destination("https://github.com/owner/repo.git")
    assert verified.resolved_ips == ("140.82.121.4",)


def test_build_clone_command_sets_isolation_and_separator(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "empty-hooks"
    target_dir = tmp_path / "repo"
    cmd = build_clone_command(
        source_url="https://github.com/owner/repo.git",
        target_dir=target_dir,
        empty_hooks_dir=hooks_dir,
        branch_or_ref="main",
    )
    assert cmd[0] == "git"
    assert "--depth" in cmd
    assert "--no-recurse-submodules" in cmd
    assert "http.followRedirects=false" in cmd
    assert "core.symlinks=false" in cmd
    assert "protocol.file.allow=never" in cmd
    assert f"core.hooksPath={hooks_dir}" in cmd
    sep_idx = cmd.index("--")
    assert cmd[sep_idx + 1] == "https://github.com/owner/repo.git"
    assert cmd[sep_idx + 2] == str(target_dir)


def test_discover_eligible_files_filters_binaries_excluded_dirs_and_symlinks(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "pkg.js").write_text("console.log(1);", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00")
    (tmp_path / "binary.dat").write_bytes(b"abc\x00def")
    (tmp_path / "huge.py").write_text("x = 1\n" * 500, encoding="utf-8")

    # Symlink outside root (if platform permits symlink creation)
    outside = tmp_path.parent / f"outside_{os.getpid()}.txt"
    outside.write_text("outside secret", encoding="utf-8")
    try:
        with contextlib.suppress(OSError):
            (tmp_path / "src" / "escape.txt").symlink_to(outside)

        result = discover_eligible_files(
            tmp_path,
            max_file_count=50,
            max_file_size_bytes=500,
            max_total_indexed_bytes=10_000,
        )
        paths = [f.relative_path for f in result.eligible_files]
        assert paths == ["src/app.py"]
        assert result.skipped_count >= 3
    finally:
        outside.unlink(missing_ok=True)


def test_discover_eligible_files_enforces_count_limit(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"f{i}.py").write_text(f"x = {i}\n", encoding="utf-8")

    with pytest.raises(RepoLimitExceededError):
        discover_eligible_files(
            tmp_path,
            max_file_count=3,
            max_file_size_bytes=1024,
            max_total_indexed_bytes=10_000,
        )


def test_local_fixture_clone_and_workspace_cleanup(tmp_path: Path) -> None:
    origin_repo = tmp_path / "origin_repo"
    origin_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=origin_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@repolens.local"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RepoLens Test"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
    )
    (origin_repo / "main.py").write_text("def greet() -> str:\n    return 'ok'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=origin_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
    )
    expected_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    cloner = GitCloner(clone_timeout_seconds=30.0, max_repo_size_bytes=10 * 1024 * 1024)
    ws_path: Path | None = None
    with isolated_temp_workspace(str(tmp_path / "ws")) as ws:
        ws_path = ws
        cloned = cloner.clone_local_fixture(origin_repo, ws)
        assert cloned.commit_sha == expected_sha
        assert cloned.resolved_ref == "main"
        assert (cloned.checkout_dir / "main.py").exists()

    assert ws_path is not None
    assert not ws_path.exists()


def test_local_fixture_clone_supports_cancellation(tmp_path: Path) -> None:
    origin_repo = tmp_path / "origin_repo"
    origin_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=origin_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@repolens.local"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RepoLens Test"],
        cwd=origin_repo,
        check=True,
        capture_output=True,
    )
    (origin_repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=origin_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=origin_repo, check=True, capture_output=True
    )

    cloner = GitCloner(clone_timeout_seconds=30.0, max_repo_size_bytes=10 * 1024 * 1024)
    ws_path: Path | None = None
    with (
        pytest.raises((GitCloneCancelledError, GitCloneError)),
        isolated_temp_workspace(str(tmp_path / "ws")) as ws,
    ):
        ws_path = ws
        cloner.clone_local_fixture(origin_repo, ws, cancel_check=lambda: True)

    assert ws_path is not None
    assert not ws_path.exists()
