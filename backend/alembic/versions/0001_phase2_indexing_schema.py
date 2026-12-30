"""Phase 2 repository indexing schema.

Revision ID: 0001_phase2_indexing
Revises:
Create Date: 2026-12-29 00:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from repolens_api.db.base import UnfixedVector

revision: str = "0001_phase2_indexing"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    op.create_table(
        "repositories",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("canonical_url", sa.String(length=512), nullable=False),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("default_branch", sa.String(length=255), nullable=True),
        sa.Column("latest_snapshot_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("canonical_url"),
        sa.UniqueConstraint("owner", "name", name="uq_repositories_owner_name"),
    )
    op.create_index("ix_repositories_updated_at", "repositories", ["updated_at"])

    op.create_table(
        "snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("branch_or_ref", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("parser_config_version", sa.String(length=64), nullable=False),
        sa.Column("chunk_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("symbol_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_source_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("clone_duration_ms", sa.Float(), nullable=True),
        sa.Column("parse_duration_ms", sa.Float(), nullable=True),
        sa.Column("persist_duration_ms", sa.Float(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('indexing', 'completed', 'failed', 'cancelled')",
            name="ck_snapshots_status",
        ),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_snapshots_repo_created", "snapshots", ["repository_id", "created_at"])
    op.create_index("ix_snapshots_repo_commit", "snapshots", ["repository_id", "commit_sha"])
    op.create_index("ix_snapshots_status", "snapshots", ["status"])

    op.create_foreign_key(
        "fk_repositories_latest_snapshot",
        "repositories",
        "snapshots",
        ["latest_snapshot_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "files",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("language", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("parse_status", sa.String(length=32), nullable=False),
        sa.Column("parse_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "parse_status IN ('parsed_ast', 'parsed_fallback', 'partial_ast', 'failed', 'skipped')",
            name="ck_files_parse_status",
        ),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("snapshot_id", "path", name="uq_files_snapshot_path"),
    )
    op.create_index("ix_files_snapshot_language", "files", ["snapshot_id", "language"])
    op.create_index("ix_files_snapshot_parse_status", "files", ["snapshot_id", "parse_status"])
    op.create_index("ix_files_content_sha256", "files", ["content_sha256"])

    op.create_table(
        "code_chunks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_uid", sa.String(length=128), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("source_text", sa.Text(), nullable=False),
        sa.Column("chunk_type", sa.String(length=64), nullable=False),
        sa.Column("qualified_name", sa.String(length=512), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("start_byte", sa.Integer(), nullable=False),
        sa.Column("end_byte", sa.Integer(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("embedding", UnfixedVector(), nullable=True),
        sa.Column("search_tsv", postgresql.TSVECTOR(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "start_line >= 1 AND end_line >= start_line", name="ck_code_chunks_lines"
        ),
        sa.CheckConstraint(
            "start_byte >= 0 AND end_byte >= start_byte", name="ck_code_chunks_bytes"
        ),
        sa.ForeignKeyConstraint(["file_id"], ["files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("file_id", "chunk_index", name="uq_code_chunks_file_index"),
        sa.UniqueConstraint("snapshot_id", "chunk_uid", name="uq_code_chunks_snapshot_uid"),
    )
    op.create_index("ix_code_chunks_snapshot_file", "code_chunks", ["snapshot_id", "file_id"])
    op.create_index("ix_code_chunks_file_line", "code_chunks", ["file_id", "start_line"])
    op.create_index("ix_code_chunks_content_sha256", "code_chunks", ["content_sha256"])

    op.create_table(
        "symbols",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("qualified_name", sa.String(length=512), nullable=False),
        sa.Column("symbol_type", sa.String(length=64), nullable=False),
        sa.Column("scope", sa.String(length=512), nullable=True),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("docstring", sa.Text(), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("start_byte", sa.Integer(), nullable=False),
        sa.Column("end_byte", sa.Integer(), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line", name="ck_symbols_lines"),
        sa.CheckConstraint("start_byte >= 0 AND end_byte >= start_byte", name="ck_symbols_bytes"),
        sa.ForeignKeyConstraint(["file_id"], ["files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_symbols_snapshot_type", "symbols", ["snapshot_id", "symbol_type"])
    op.create_index("ix_symbols_snapshot_name", "symbols", ["snapshot_id", "name"])
    op.create_index(
        "ix_symbols_snapshot_qualified_name", "symbols", ["snapshot_id", "qualified_name"]
    )
    op.create_index("ix_symbols_file_line", "symbols", ["file_id", "start_line"])

    op.create_table(
        "dependency_edges",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_file_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target_file_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_symbol_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("target_symbol_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("edge_type", sa.String(length=64), nullable=False),
        sa.Column("target_identifier", sa.String(length=512), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_file_id"], ["files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_file_id"], ["files.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_symbol_id"], ["symbols.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["target_symbol_id"], ["symbols.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_dependency_edges_snapshot_type", "dependency_edges", ["snapshot_id", "edge_type"]
    )
    op.create_index("ix_dependency_edges_source_file", "dependency_edges", ["source_file_id"])
    op.create_index("ix_dependency_edges_target_file", "dependency_edges", ["target_file_id"])

    op.create_table(
        "indexing_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("requested_ref", sa.String(length=255), nullable=True),
        sa.Column("resolved_commit_sha", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_stage", sa.String(length=64), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("discovered_files", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_files", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("produced_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("extracted_symbols", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_indexing_jobs_status",
        ),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_indexing_jobs_active_repo",
        "indexing_jobs",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("ix_indexing_jobs_status_retry", "indexing_jobs", ["status", "next_retry_at"])
    op.create_index(
        "ix_indexing_jobs_status_heartbeat", "indexing_jobs", ["status", "heartbeat_at"]
    )
    op.create_index(
        "ix_indexing_jobs_repo_created", "indexing_jobs", ["repository_id", "created_at"]
    )

    # Enforce immutability of completed snapshots at the database level.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_completed_snapshot_mutation()
        RETURNS TRIGGER AS $$
        BEGIN
            IF OLD.status = 'completed' THEN
                RAISE EXCEPTION 'Completed snapshot % is immutable and cannot be modified.', OLD.id;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE TRIGGER trg_snapshots_immutable_completed
        BEFORE UPDATE ON snapshots
        FOR EACH ROW
        EXECUTE FUNCTION prevent_completed_snapshot_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_snapshots_immutable_completed ON snapshots;")
    op.execute("DROP FUNCTION IF EXISTS prevent_completed_snapshot_mutation();")

    op.drop_index("ix_indexing_jobs_repo_created", table_name="indexing_jobs")
    op.drop_index("ix_indexing_jobs_status_heartbeat", table_name="indexing_jobs")
    op.drop_index("ix_indexing_jobs_status_retry", table_name="indexing_jobs")
    op.drop_index("uq_indexing_jobs_active_repo", table_name="indexing_jobs")
    op.drop_table("indexing_jobs")

    op.drop_index("ix_dependency_edges_target_file", table_name="dependency_edges")
    op.drop_index("ix_dependency_edges_source_file", table_name="dependency_edges")
    op.drop_index("ix_dependency_edges_snapshot_type", table_name="dependency_edges")
    op.drop_table("dependency_edges")

    op.drop_index("ix_symbols_file_line", table_name="symbols")
    op.drop_index("ix_symbols_snapshot_qualified_name", table_name="symbols")
    op.drop_index("ix_symbols_snapshot_name", table_name="symbols")
    op.drop_index("ix_symbols_snapshot_type", table_name="symbols")
    op.drop_table("symbols")

    op.drop_index("ix_code_chunks_content_sha256", table_name="code_chunks")
    op.drop_index("ix_code_chunks_file_line", table_name="code_chunks")
    op.drop_index("ix_code_chunks_snapshot_file", table_name="code_chunks")
    op.drop_table("code_chunks")

    op.drop_index("ix_files_content_sha256", table_name="files")
    op.drop_index("ix_files_snapshot_parse_status", table_name="files")
    op.drop_index("ix_files_snapshot_language", table_name="files")
    op.drop_table("files")

    op.drop_constraint("fk_repositories_latest_snapshot", "repositories", type_="foreignkey")
    op.drop_index("ix_snapshots_status", table_name="snapshots")
    op.drop_index("ix_snapshots_repo_commit", table_name="snapshots")
    op.drop_index("ix_snapshots_repo_created", table_name="snapshots")
    op.drop_table("snapshots")

    op.drop_index("ix_repositories_updated_at", table_name="repositories")
    op.drop_table("repositories")
