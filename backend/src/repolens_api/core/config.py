"""Application settings loaded from environment variables with secret protection."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed, secret-aware runtime configuration for the RepoLens API."""

    model_config = SettingsConfigDict(
        env_prefix="REPOLENS_",
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "RepoLens"
    version: str = "0.1.0"
    phase: str = "phase-1-foundation"
    env: Literal["development", "staging", "production", "test"] = "development"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    api_host: str = "0.0.0.0"
    api_port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )

    database_url: SecretStr = Field(
        default=SecretStr(
            "postgresql://repolens:repolens_dev_password_change_me@localhost:5432/repolens"
        ),
        validation_alias=AliasChoices("REPOLENS_DATABASE_URL", "DATABASE_URL"),
    )
    db_connect_timeout_seconds: float = Field(default=2.0, gt=0.1, le=30.0)

    redis_url: SecretStr = Field(
        default=SecretStr("redis://localhost:6379/0"),
        validation_alias=AliasChoices("REPOLENS_REDIS_URL", "REDIS_URL"),
    )
    redis_connect_timeout_seconds: float = Field(default=2.0, gt=0.1, le=30.0)

    gemini_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("REPOLENS_GEMINI_API_KEY", "GEMINI_API_KEY"),
    )
    github_token: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("REPOLENS_GITHUB_TOKEN", "GITHUB_TOKEN"),
    )

    @field_validator("gemini_api_key", "github_token", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def database_target_label(self) -> str:
        """Return a non-secret host:port/db summary for diagnostics."""
        parsed = urlparse(self.database_url.get_secret_value())
        host = parsed.hostname or "unknown"
        port = parsed.port or 5432
        db_name = parsed.path.lstrip("/") or "postgres"
        return f"{host}:{port}/{db_name}"

    def redis_target_label(self) -> str:
        """Return a non-secret host:port/db summary for diagnostics."""
        parsed = urlparse(self.redis_url.get_secret_value())
        host = parsed.hostname or "unknown"
        port = parsed.port or 6379
        db_idx = parsed.path.lstrip("/") or "0"
        return f"{host}:{port}/{db_idx}"

    def has_gemini_key(self) -> bool:
        """Return whether a non-empty Gemini API key is configured."""
        return bool(self.gemini_api_key and self.gemini_api_key.get_secret_value().strip())

    def has_github_token(self) -> bool:
        """Return whether a non-empty GitHub token is configured."""
        return bool(self.github_token and self.github_token.get_secret_value().strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()
