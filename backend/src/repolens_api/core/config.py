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
    version: str = "1.0.0"
    phase: str = "phase-5-incremental-indexing"
    env: Literal["development", "staging", "production", "test"] = "development"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
    )

    database_url: SecretStr = Field(
        default=SecretStr(
            "postgresql://repolens:repolens_dev_password_change_me@127.0.0.1:5432/repolens"
        ),
        validation_alias=AliasChoices("REPOLENS_DATABASE_URL", "DATABASE_URL"),
    )
    db_connect_timeout_seconds: float = Field(default=2.0, gt=0.1, le=30.0)

    redis_url: SecretStr = Field(
        default=SecretStr("redis://127.0.0.1:6379/0"),
        validation_alias=AliasChoices("REPOLENS_REDIS_URL", "REDIS_URL"),
    )
    redis_connect_timeout_seconds: float = Field(default=2.0, gt=0.1, le=30.0)

    # --- Phase 2: Worker, Ingestion & AST Indexing Limits ---
    worker_concurrency: int = Field(default=2, ge=1, le=32)
    worker_id: str | None = None
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0.05, le=30.0)
    worker_heartbeat_interval_seconds: float = Field(default=10.0, gt=1.0, le=120.0)
    worker_stale_job_timeout_seconds: float = Field(default=120.0, gt=10.0, le=3600.0)
    worker_reconcile_interval_seconds: float = Field(default=15.0, gt=1.0, le=300.0)

    job_timeout_seconds: float = Field(default=300.0, gt=10.0, le=3600.0)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_retry_backoff_base_seconds: float = Field(default=5.0, ge=0.5, le=300.0)

    clone_timeout_seconds: float = Field(default=120.0, gt=5.0, le=900.0)
    max_repo_size_bytes: int = Field(default=150 * 1024 * 1024, ge=1024 * 1024)
    max_file_count: int = Field(default=5000, ge=10, le=100000)
    max_file_size_bytes: int = Field(default=512 * 1024, ge=1024, le=10 * 1024 * 1024)
    max_total_indexed_bytes: int = Field(default=50 * 1024 * 1024, ge=1024 * 1024)
    parse_timeout_seconds: float = Field(default=60.0, gt=1.0, le=600.0)
    parse_memory_limit_mb: int = Field(default=512, ge=64, le=8192)
    temp_workspace_dir: str | None = None

    chunk_max_chars: int = Field(default=1800, ge=200, le=16000)
    chunk_min_chars: int = Field(default=120, ge=20, le=2000)
    chunk_overlap_chars: int = Field(default=200, ge=0, le=2000)
    parser_config_version: str = "ts-0.24-v1"

    # --- Phase 3: Embeddings, Hybrid Retrieval & Citation-Backed RAG ---
    embedding_provider: Literal["gemini", "deterministic_test"] = "gemini"
    embedding_model: str = "gemini-embedding-001"
    embedding_dimensions: int = Field(default=1536, ge=128, le=3072)
    embedding_config_version: str = "emb-v1"
    embedding_batch_size: int = Field(default=32, ge=1, le=100)
    embedding_max_concurrency: int = Field(default=4, ge=1, le=16)
    embedding_timeout_seconds: float = Field(default=30.0, gt=1.0, le=300.0)
    embedding_max_retries: int = Field(default=4, ge=0, le=10)
    embedding_backoff_base_seconds: float = Field(default=1.0, ge=0.1, le=60.0)
    embedding_max_requests_per_job: int = Field(default=500, ge=1, le=100000)
    embedding_max_estimated_cost_usd_per_job: float = Field(default=1.0, ge=0.0, le=1000.0)

    gemini_generation_model: str = "gemini-3.5-flash-lite"
    gemini_generation_timeout_seconds: float = Field(default=60.0, gt=1.0, le=300.0)
    gemini_generation_max_output_tokens: int = Field(default=2048, ge=128, le=16384)
    gemini_generation_temperature: float = Field(default=0.1, ge=0.0, le=2.0)

    rag_rrf_k: int = Field(default=60, ge=1, le=1000)
    rag_context_token_budget: int = Field(default=6000, ge=500, le=100000)
    rag_dense_candidates: int = Field(default=30, ge=1, le=200)
    rag_lexical_candidates: int = Field(default=30, ge=1, le=200)
    rag_final_top_k: int = Field(default=8, ge=1, le=30)
    rag_hnsw_ef_search: int = Field(default=80, ge=10, le=1000)

    # --- Phase 4: Dependency Graph & Code Intelligence ---
    graph_max_depth: int = Field(default=4, ge=1, le=8)
    graph_max_nodes: int = Field(default=250, ge=10, le=1000)
    graph_max_edges: int = Field(default=600, ge=10, le=3000)
    graph_path_max_nodes: int = Field(default=500, ge=10, le=5000)
    graph_path_max_edges: int = Field(default=1500, ge=10, le=10000)
    graph_cycle_max_scan_edges: int = Field(default=50000, ge=100, le=500000)
    graph_cycle_max_nodes_per_component: int = Field(default=50, ge=5, le=500)
    graph_cycle_max_edges_per_component: int = Field(default=120, ge=5, le=1000)
    graph_query_timeout_ms: int = Field(default=3000, ge=100, le=30000)
    graph_rag_max_edges: int = Field(default=12, ge=0, le=50)

    # --- Phase 5: Incremental Indexing, Webhooks, Retention & Hardening ---
    incremental_git_fetch_depth: int = Field(default=50, ge=2, le=500)
    auto_embed_on_incremental: bool = True
    snapshot_retention_count: int = Field(default=5, ge=1, le=100)
    snapshot_retention_max_age_days: int = Field(default=30, ge=0, le=3650)
    webhook_max_payload_bytes: int = Field(default=1_048_576, ge=1024, le=10_485_760)
    api_max_request_bytes: int = Field(default=2 * 1024 * 1024, ge=4096, le=20 * 1024 * 1024)

    gemini_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("REPOLENS_GEMINI_API_KEY", "GEMINI_API_KEY"),
    )
    github_token: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("REPOLENS_GITHUB_TOKEN", "GITHUB_TOKEN"),
    )
    github_webhook_secret: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("REPOLENS_GITHUB_WEBHOOK_SECRET", "GITHUB_WEBHOOK_SECRET"),
    )

    @field_validator("gemini_api_key", "github_token", "github_webhook_secret", mode="before")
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

    def sqlalchemy_database_url(self) -> str:
        """Return a SQLAlchemy-compatible psycopg v3 DSN without exposing it in diagnostics."""
        raw = self.database_url.get_secret_value()
        if raw.startswith("postgresql+psycopg://"):
            return raw
        if raw.startswith("postgresql://"):
            return "postgresql+psycopg://" + raw.removeprefix("postgresql://")
        if raw.startswith("postgres://"):
            return "postgresql+psycopg://" + raw.removeprefix("postgres://")
        return raw

    def has_gemini_key(self) -> bool:
        """Return whether a non-empty Gemini API key is configured."""
        return bool(self.gemini_api_key and self.gemini_api_key.get_secret_value().strip())

    def has_github_token(self) -> bool:
        """Return whether a non-empty GitHub token is configured."""
        return bool(self.github_token and self.github_token.get_secret_value().strip())

    def has_github_webhook_secret(self) -> bool:
        """Return whether a non-empty GitHub webhook secret is configured."""
        return bool(
            self.github_webhook_secret and self.github_webhook_secret.get_secret_value().strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()
