"""FastAPI dependency providers for database sessions and Redis job queue."""

from __future__ import annotations

from fastapi import Depends, Request

from repolens_api.ai.embeddings import EmbeddingProvider, build_embedding_provider
from repolens_api.core.config import Settings, get_settings
from repolens_api.db.session import Database
from repolens_api.rag.generator import GenerationProvider, build_generation_provider
from repolens_api.worker.queue import RedisJobQueue


def get_database(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> Database:
    """Return the shared Database instance bound to app.state."""
    db: Database | None = getattr(request.app.state, "database", None)
    if db is None:
        db = Database(
            settings.sqlalchemy_database_url(),
            connect_timeout_seconds=settings.db_connect_timeout_seconds,
        )
        request.app.state.database = db
    return db


def get_job_queue(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> RedisJobQueue:
    """Return the shared RedisJobQueue instance bound to app.state."""
    queue: RedisJobQueue | None = getattr(request.app.state, "job_queue", None)
    if queue is None:
        queue = RedisJobQueue(
            settings.redis_url.get_secret_value(),
            connect_timeout_seconds=settings.redis_connect_timeout_seconds,
        )
        request.app.state.job_queue = queue
    return queue


def get_embedding_provider(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> EmbeddingProvider:
    """Return a cached EmbeddingProvider bound to app.state or construct from Settings."""
    provider: EmbeddingProvider | None = getattr(request.app.state, "embedding_provider", None)
    if provider is None:
        provider = build_embedding_provider(settings)
        request.app.state.embedding_provider = provider
    return provider


def get_generation_provider(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> GenerationProvider:
    """Return a cached GenerationProvider bound to app.state or construct from Settings."""
    provider: GenerationProvider | None = getattr(request.app.state, "generation_provider", None)
    if provider is None:
        provider = build_generation_provider(settings)
        request.app.state.generation_provider = provider
    return provider
