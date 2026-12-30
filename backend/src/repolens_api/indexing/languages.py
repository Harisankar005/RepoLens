"""Language detection and AST adapter registry."""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath

AST_SUPPORTED_LANGUAGES = frozenset({"python", "javascript", "typescript", "tsx", "go"})

_EXTENSION_MAP: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".md": "markdown",
    ".mdx": "markdown",
    ".txt": "text",
    ".rst": "rst",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
    ".cfg": "ini",
    ".conf": "text",
    ".sql": "sql",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".ps1": "powershell",
    ".css": "css",
    ".scss": "scss",
    ".html": "html",
    ".htm": "html",
    ".xml": "xml",
    ".svg": "xml",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".swift": "swift",
    ".dart": "dart",
    ".r": "r",
    ".lua": "lua",
}

_FILENAME_MAP: dict[str, str] = {
    "dockerfile": "dockerfile",
    "makefile": "makefile",
    "readme": "markdown",
    "license": "text",
    ".gitignore": "text",
    ".editorconfig": "ini",
    ".env.example": "dotenv",
}


def detect_language(relative_path: str) -> str:
    """Detect canonical language identifier from a repository-relative POSIX path."""
    path_obj = PurePosixPath(relative_path)
    filename_lower = path_obj.name.lower()

    if filename_lower in _FILENAME_MAP:
        return _FILENAME_MAP[filename_lower]

    if filename_lower.startswith("dockerfile."):
        return "dockerfile"

    suffix = path_obj.suffix.lower()
    if suffix in _EXTENSION_MAP:
        return _EXTENSION_MAP[suffix]

    return "text"


def is_ast_supported(language: str) -> bool:
    """Return True when a dedicated Tree-sitter AST adapter exists for the language."""
    return language in AST_SUPPORTED_LANGUAGES


def get_language_rules_fingerprint() -> str:
    """Return a deterministic SHA-256 fingerprint of language support and extension mappings."""
    payload = json.dumps(
        {
            "ast_supported": sorted(AST_SUPPORTED_LANGUAGES),
            "extensions": sorted(_EXTENSION_MAP.items()),
            "filenames": sorted(_FILENAME_MAP.items()),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
