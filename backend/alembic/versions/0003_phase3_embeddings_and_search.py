"""Phase 3 versioned embedding storage, readiness metadata, and hybrid search indexes.

Revision ID: 0003_phase3_embeddings_and_search
Revises: 0002_job_attempt_token
Create Date: 2026-12-30 00:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from repolens_api.db.base import UnfixedVector

revision: str = "0003_phase3_embeddings_and_search"
down_revision: str | Sequence[str] | None = "0002_job_attempt_token"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # 1. Code-aware lexical search column & backfill for existing Phase 2 snapshots.
    op.add_column("code_chunks", sa.Column("lexical_text", sa.Text(), nullable=True))
    op.create_index(
        "ix_code_chunks_snapshot_qualified_name",
        "code_chunks",
        ["snapshot_id", "qualified_name"],
    )

    op.execute(
        r"""
        UPDATE code_chunks AS cc
        SET lexical_text = left(
            trim(both ' ' from regexp_replace(
                lower(
                    coalesce(f.path, '') || ' ' ||
                    coalesce(cc.qualified_name, '') || ' ' ||
                    regexp_replace(
                        regexp_replace(
                            coalesce(f.path, '') || ' ' ||
                            coalesce(cc.qualified_name, '') || ' ' ||
                            cc.source_text,
                            '([a-z0-9])([A-Z])',
                            '\1 \2',
                            'g'
                        ),
                        '[^A-Za-z0-9]+',
                        ' ',
                        'g'
                    )
                ),
                '\s+',
                ' ',
                'g'
            )),
            16000
        )
        FROM files AS f
        WHERE cc.file_id = f.id
          AND cc.lexical_text IS NULL;
        """
    )

    op.execute(
        """
        UPDATE code_chunks AS cc
        SET search_tsv =
            setweight(
                to_tsvector(
                    'simple',
                    coalesce(f.path, '') || ' ' || coalesce(cc.qualified_name, '')
                ),
                'A'
            )
            || setweight(
                to_tsvector('simple', coalesce(cc.lexical_text, cc.source_text)),
                'B'
            )
        FROM files AS f
        WHERE cc.file_id = f.id
          AND cc.search_tsv IS NULL;
        """
    )

    op.execute("CREATE INDEX ix_code_chunks_search_tsv_gin ON code_chunks USING gin (search_tsv);")
    op.execute(
        "CREATE INDEX ix_code_chunks_qualified_name_trgm "
        "ON code_chunks USING gin (qualified_name gin_trgm_ops);"
    )
    op.execute(
        "CREATE INDEX ix_code_chunks_source_text_trgm "
        "ON code_chunks USING gin (source_text gin_trgm_ops);"
    )
    op.execute("CREATE INDEX ix_files_path_trgm ON files USING gin (path gin_trgm_ops);")

    # 2. Separate, versioned embedding storage preserving immutable Phase 2 snapshots.
    op.create_table(
        "chunk_embeddings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(length=64), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("embedding", UnfixedVector(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "dimensions >= 128 AND dimensions <= 3072",
            name="ck_chunk_embeddings_dimensions",
        ),
        sa.ForeignKeyConstraint(["chunk_id"], ["code_chunks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "chunk_id",
            "model_name",
            "dimensions",
            "config_version",
            name="uq_chunk_embeddings_space",
        ),
    )
    op.create_index(
        "ix_chunk_embeddings_snapshot_space",
        "chunk_embeddings",
        ["snapshot_id", "model_name", "dimensions", "config_version"],
    )
    op.create_index(
        "ix_chunk_embeddings_cache_lookup",
        "chunk_embeddings",
        ["input_hash", "model_name", "dimensions", "config_version"],
    )
    op.create_index(
        "ix_chunk_embeddings_repo_snapshot",
        "chunk_embeddings",
        ["repository_id", "snapshot_id"],
    )

    # Dimension-specific HNSW cosine indexes for recommended pgvector dims (<=2000).
    op.execute(
        """
        CREATE INDEX ix_chunk_embeddings_hnsw_1536
        ON chunk_embeddings
        USING hnsw ((embedding::vector(1536)) vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        WHERE dimensions = 1536;
        """
    )
    op.execute(
        """
        CREATE INDEX ix_chunk_embeddings_hnsw_768
        ON chunk_embeddings
        USING hnsw ((embedding::vector(768)) vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        WHERE dimensions = 768;
        """
    )

    # 3. Resumable, attempt-fenced embedding job lifecycle table.
    op.create_table(
        "embedding_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_stage", sa.String(length=64), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("total_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("eligible_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedded_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unique_inputs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provider_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("attempt_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_embedding_jobs_status",
        ),
        sa.CheckConstraint(
            "dimensions >= 128 AND dimensions <= 3072",
            name="ck_embedding_jobs_dimensions",
        ),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_embedding_jobs_active_snapshot_space",
        "embedding_jobs",
        ["snapshot_id", "model_name", "dimensions", "config_version"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("ix_embedding_jobs_status_retry", "embedding_jobs", ["status", "next_retry_at"])
    op.create_index(
        "ix_embedding_jobs_status_heartbeat", "embedding_jobs", ["status", "heartbeat_at"]
    )
    op.create_index(
        "ix_embedding_jobs_repo_created", "embedding_jobs", ["repository_id", "created_at"]
    )

    # 4. Snapshot embedding readiness table decoupled from immutable snapshots.
    op.create_table(
        "snapshot_embedding_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("total_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedded_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=128), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("ready_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('not_started', 'in_progress', 'ready', 'partial', 'failed')",
            name="ck_snapshot_embedding_states_status",
        ),
        sa.ForeignKeyConstraint(["last_job_id"], ["embedding_jobs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "snapshot_id",
            "model_name",
            "dimensions",
            "config_version",
            name="uq_snapshot_embedding_states_space",
        ),
    )
    op.create_index(
        "ix_snapshot_embedding_states_repo",
        "snapshot_embedding_states",
        ["repository_id", "snapshot_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_snapshot_embedding_states_repo", table_name="snapshot_embedding_states")
    op.drop_table("snapshot_embedding_states")

    op.drop_index("ix_embedding_jobs_repo_created", table_name="embedding_jobs")
    op.drop_index("ix_embedding_jobs_status_heartbeat", table_name="embedding_jobs")
    op.drop_index("ix_embedding_jobs_status_retry", table_name="embedding_jobs")
    op.drop_index("uq_embedding_jobs_active_snapshot_space", table_name="embedding_jobs")
    op.drop_table("embedding_jobs")

    op.execute("DROP INDEX IF EXISTS ix_chunk_embeddings_hnsw_768;")
    op.execute("DROP INDEX IF EXISTS ix_chunk_embeddings_hnsw_1536;")
    op.drop_index("ix_chunk_embeddings_repo_snapshot", table_name="chunk_embeddings")
    op.drop_index("ix_chunk_embeddings_cache_lookup", table_name="chunk_embeddings")
    op.drop_index("ix_chunk_embeddings_snapshot_space", table_name="chunk_embeddings")
    op.drop_table("chunk_embeddings")

    op.execute("DROP INDEX IF EXISTS ix_files_path_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_source_text_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_qualified_name_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_code_chunks_search_tsv_gin;")
    op.drop_index("ix_code_chunks_snapshot_qualified_name", table_name="code_chunks")
    op.drop_column("code_chunks", "lexical_text")
