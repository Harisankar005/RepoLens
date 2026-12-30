"""Secure GitHub URL validation and canonicalization."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from repolens_api.core.exceptions import ValidationError

_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_REF_ALLOWED_RE = re.compile(r"^[A-Za-z0-9._/-]{1,255}$")
_UNSAFE_REF_TOKENS = ("..", "@{", "~", "^", ":", "?", "*", "[", "\\", "//")


@dataclass(frozen=True, slots=True)
class CanonicalGitHubRepo:
    """Normalized public GitHub repository identity."""

    owner: str
    name: str
    canonical_url: str
    clone_url: str


def validate_github_url(raw_url: str) -> CanonicalGitHubRepo:
    """Validate and normalize a public HTTPS GitHub repository URL.

    Rejects non-HTTPS schemes, embedded credentials, non-GitHub hosts, local paths,
    private network targets, explicit non-443 ports, query strings, fragments,
    traversal segments, and Git option-injection inputs.
    """
    if not isinstance(raw_url, str):
        raise ValidationError("Repository URL must be a string.", code="invalid_repository_url")

    candidate = raw_url.strip()
    if not candidate:
        raise ValidationError("Repository URL is required.", code="invalid_repository_url")

    if candidate.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise ValidationError(
            "Repository URL contains invalid control characters or unsafe leading dash.",
            code="invalid_repository_url",
        )

    if "\\" in candidate or "@" in candidate:
        raise ValidationError(
            "Repository URL must not contain backslashes or embedded credentials.",
            code="invalid_repository_url",
        )

    parsed = urlparse(candidate)
    if parsed.scheme.lower() != "https":
        raise ValidationError(
            "Only public HTTPS GitHub repository URLs "
            "(https://github.com/owner/repo) are supported.",
            code="unsupported_protocol",
        )

    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(
            "Repository URL must not include embedded credentials.",
            code="embedded_credentials_forbidden",
        )

    if parsed.query or parsed.fragment or parsed.params:
        raise ValidationError(
            "Repository URL must not include query parameters or fragments.",
            code="invalid_repository_url",
        )

    hostname = (parsed.hostname or "").lower()
    if hostname not in _GITHUB_HOSTS:
        raise ValidationError(
            "Only public github.com repositories are permitted.",
            code="unsupported_host",
        )

    if parsed.port is not None and parsed.port != 443:
        raise ValidationError(
            "Non-standard ports are not allowed for GitHub repository URLs.",
            code="invalid_repository_url",
        )

    path = parsed.path.strip("/")
    segments = [seg for seg in path.split("/") if seg]
    if len(segments) != 2:
        raise ValidationError(
            "Repository URL must target a repository root: https://github.com/<owner>/<repo>.",
            code="malformed_repository_path",
        )

    owner_raw, repo_raw = segments
    if repo_raw.endswith(".git"):
        repo_raw = repo_raw[:-4]

    if owner_raw in {".", ".."} or repo_raw in {".", ".."}:
        raise ValidationError(
            "Repository path traversal segments are not allowed.",
            code="malformed_repository_path",
        )

    if not _OWNER_RE.match(owner_raw) or "--" in owner_raw:
        raise ValidationError(
            "Invalid GitHub repository owner name.",
            code="malformed_repository_path",
        )

    if not repo_raw or repo_raw.startswith("-") or not _REPO_RE.match(repo_raw):
        raise ValidationError(
            "Invalid GitHub repository name.",
            code="malformed_repository_path",
        )

    owner = owner_raw.lower()
    name = repo_raw.lower()
    canonical_url = f"https://github.com/{owner}/{name}"
    clone_url = f"{canonical_url}.git"
    return CanonicalGitHubRepo(
        owner=owner,
        name=name,
        canonical_url=canonical_url,
        clone_url=clone_url,
    )


def validate_git_ref(raw_ref: str | None) -> str | None:
    """Validate an optional branch, tag, or commit reference against Git injection rules."""
    if raw_ref is None:
        return None

    ref = raw_ref.strip()
    if not ref:
        return None

    if ref.startswith("-") or ref.startswith("/") or ref.endswith("/"):
        raise ValidationError(
            "Git reference cannot start with '-' or start/end with '/'.",
            code="invalid_git_ref",
        )

    if ref.startswith(".") or ref.endswith(".") or ref.endswith(".lock"):
        raise ValidationError(
            "Git reference cannot start/end with '.' or end with '.lock'.",
            code="invalid_git_ref",
        )

    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in ref):
        raise ValidationError(
            "Git reference contains invalid whitespace or control characters.",
            code="invalid_git_ref",
        )

    if any(token in ref for token in _UNSAFE_REF_TOKENS):
        raise ValidationError(
            "Git reference contains prohibited Git refspec characters.",
            code="invalid_git_ref",
        )

    if not _REF_ALLOWED_RE.match(ref):
        raise ValidationError(
            "Git reference contains unsupported characters or exceeds 255 characters.",
            code="invalid_git_ref",
        )

    return ref
