"""SQLAlchemy declarative base and custom PostgreSQL column types."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import UserDefinedType


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class UnfixedVector(UserDefinedType[Any]):
    """Unfixed pgvector column type preparing the schema for Phase 3 embeddings.

    Intentionally omits an arbitrary embedding dimension prior to Phase 3.
    """

    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "vector"


class Base(DeclarativeBase):
    """Declarative base for all RepoLens ORM models."""
