"""Database engine, session factory, and Windows-safe async execution bridge."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

T = TypeVar("T")


class Database:
    """Manages SQLAlchemy connection pooling and synchronous/async session execution."""

    def __init__(self, sqlalchemy_url: str, *, connect_timeout_seconds: float = 5.0) -> None:
        self.engine: Engine = create_engine(
            sqlalchemy_url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
            connect_args={"connect_timeout": max(1, int(connect_timeout_seconds))},
        )
        self._session_factory = sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            autoflush=False,
        )

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """Yield a transactional SQLAlchemy session with automatic commit/rollback."""
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    async def run_in_session(self, fn: Callable[[Session], T]) -> T:
        """Execute a synchronous session operation on a worker thread.

        Using synchronous psycopg v3 inside asyncio.to_thread avoids Windows
        ProactorEventLoop incompatibility while keeping FastAPI handlers non-blocking.
        """

        def _runner() -> T:
            with self.session_scope() as session:
                return fn(session)

        return await asyncio.to_thread(_runner)

    def get_alembic_revision(self) -> str | None:
        """Return the current Alembic schema revision if the alembic_version table exists."""
        with self.engine.connect() as conn:
            exists = conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = 'alembic_version')"
                )
            ).scalar()
            if not exists:
                return None
            row = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar()
            return str(row) if row else None

    def dispose(self) -> None:
        """Dispose connection pool resources."""
        self.engine.dispose()
