"""Add attempt_token ownership fencing column to indexing_jobs.

Revision ID: 0002_job_attempt_token
Revises: 0001_phase2_indexing
Create Date: 2026-12-29 22:50:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_job_attempt_token"
down_revision: str | Sequence[str] | None = "0001_phase2_indexing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "indexing_jobs",
        sa.Column("attempt_token", postgresql.UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("indexing_jobs", "attempt_token")
