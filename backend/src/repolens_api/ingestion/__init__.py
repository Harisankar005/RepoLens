"""Secure GitHub repository ingestion package."""

from repolens_api.ingestion.file_filter import (
    DiscoveredFile,
    FileDiscoveryResult,
    RepoLimitExceededError,
    discover_eligible_files,
)
from repolens_api.ingestion.git_cloner import (
    ClonedRepository,
    GitCloneCancelledError,
    GitCloneError,
    GitCloner,
    build_clone_command,
    isolated_temp_workspace,
)
from repolens_api.ingestion.network_guard import (
    SsrfBlockedError,
    VerifiedDestination,
    is_public_ip,
    verify_public_github_destination,
)
from repolens_api.ingestion.url_validator import (
    CanonicalGitHubRepo,
    validate_git_ref,
    validate_github_url,
)

__all__ = [
    "CanonicalGitHubRepo",
    "ClonedRepository",
    "DiscoveredFile",
    "FileDiscoveryResult",
    "GitCloneCancelledError",
    "GitCloneError",
    "GitCloner",
    "RepoLimitExceededError",
    "SsrfBlockedError",
    "VerifiedDestination",
    "build_clone_command",
    "discover_eligible_files",
    "is_public_ip",
    "isolated_temp_workspace",
    "validate_git_ref",
    "validate_github_url",
    "verify_public_github_destination",
]
