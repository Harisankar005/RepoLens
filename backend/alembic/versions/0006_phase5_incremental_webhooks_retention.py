"""Phase 5: incremental indexing metadata, webhook deliveries, and snapshot retention.

Revision ID: 0006_phase5_incremental_sync
Revises: 0005_phase4_graph_integrity_scc
Create Date: 2026-12-30 21:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_phase5_incremental_sync"
down_revision: str | Sequence[str] | None = "0005_phase4_graph_integrity_scc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Snapshot incremental lineage, diff summary, graph timing, and retention protection
    op.add_column(
        "snapshots",
        sa.Column("parent_snapshot_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "snapshots",
        sa.Column("indexing_mode", sa.String(length=32), nullable=False, server_default="full"),
    )
    op.add_column(
        "snapshots",
        sa.Column("fallback_reason", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "diff_summary_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_recompute_duration_ms", sa.Float(), nullable=True),
    )
    op.create_table(
        "snapshot_retention_pins",
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("pinned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("snapshot_id"),
    )
    op.create_check_constraint(
        "ck_snapshots_indexing_mode",
        "snapshots",
        "indexing_mode IN ('full', 'incremental', 'no_change')",
    )

    # 2. Cached per-file dependency hints for incremental graph rebuilds without full AST re-parse
    op.add_column(
        "files",
        sa.Column(
            "dependency_hints_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )

    # 3. Webhook deliveries table for durable signature-verified ingestion & deduplication
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("delivery_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("repository_full_name", sa.String(length=256), nullable=False),
        sa.Column("branch_ref", sa.String(length=255), nullable=True),
        sa.Column("before_sha", sa.String(length=64), nullable=True),
        sa.Column("after_sha", sa.String(length=64), nullable=True),
        sa.Column("commit_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signature_verified", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("status_reason", sa.String(length=255), nullable=True),
        sa.Column("indexing_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "payload_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('accepted', 'ignored', 'coalesced', 'out_of_order', "
            "'duplicate', 'rejected')",
            name="ck_webhook_deliveries_status",
        ),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["indexing_job_id"], ["indexing_jobs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("delivery_id", name="uq_webhook_deliveries_delivery_id"),
    )
    op.create_index(
        "ix_webhook_deliveries_repo_received",
        "webhook_deliveries",
        ["repository_id", "received_at"],
    )
    op.create_index(
        "ix_webhook_deliveries_event_status",
        "webhook_deliveries",
        ["event_type", "status"],
    )

    # 4. IndexingJob incremental telemetry, trigger source, and coalescing indexes
    op.add_column(
        "indexing_jobs",
        sa.Column("indexing_mode", sa.String(length=32), nullable=False, server_default="auto"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("base_snapshot_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("base_commit_sha", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("target_commit_sha", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("trigger_source", sa.String(length=32), nullable=False, server_default="manual"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("webhook_delivery_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("reused_files", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("reparsed_files", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("reused_chunks", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("recomputed_chunks", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("reused_embeddings", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("fallback_reason", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "indexing_jobs",
        sa.Column("coalesced_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_foreign_key(
        "fk_indexing_jobs_base_snapshot",
        "indexing_jobs",
        "snapshots",
        ["base_snapshot_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_indexing_jobs_webhook_delivery",
        "indexing_jobs",
        "webhook_deliveries",
        ["webhook_delivery_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_indexing_jobs_indexing_mode",
        "indexing_jobs",
        "indexing_mode IN ('auto', 'full', 'incremental', 'no_change')",
    )
    op.create_check_constraint(
        "ck_indexing_jobs_trigger_source",
        "indexing_jobs",
        "trigger_source IN ('manual', 'webhook', 'scheduled')",
    )

    # Replace single active index with separate running and queued unique partial indexes
    # so rapid webhook pushes can coalesce into at most 1 queued job while another runs.
    op.drop_index("uq_indexing_jobs_active_repo", table_name="indexing_jobs")
    op.create_index(
        "uq_indexing_jobs_running_repo",
        "indexing_jobs",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "uq_indexing_jobs_queued_repo",
        "indexing_jobs",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("status = 'queued'"),
    )


def downgrade() -> None:
    op.drop_index("uq_indexing_jobs_queued_repo", table_name="indexing_jobs")
    op.drop_index("uq_indexing_jobs_running_repo", table_name="indexing_jobs")
    op.create_index(
        "uq_indexing_jobs_active_repo",
        "indexing_jobs",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.drop_constraint("ck_indexing_jobs_trigger_source", "indexing_jobs", type_="check")
    op.drop_constraint("ck_indexing_jobs_indexing_mode", "indexing_jobs", type_="check")
    op.drop_constraint("fk_indexing_jobs_webhook_delivery", "indexing_jobs", type_="foreignkey")
    op.drop_constraint("fk_indexing_jobs_base_snapshot", "indexing_jobs", type_="foreignkey")
    op.drop_column("indexing_jobs", "coalesced_count")
    op.drop_column("indexing_jobs", "fallback_reason")
    op.drop_column("indexing_jobs", "reused_embeddings")
    op.drop_column("indexing_jobs", "recomputed_chunks")
    op.drop_column("indexing_jobs", "reused_chunks")
    op.drop_column("indexing_jobs", "reparsed_files")
    op.drop_column("indexing_jobs", "reused_files")
    op.drop_column("indexing_jobs", "webhook_delivery_id")
    op.drop_column("indexing_jobs", "trigger_source")
    op.drop_column("indexing_jobs", "target_commit_sha")
    op.drop_column("indexing_jobs", "base_commit_sha")
    op.drop_column("indexing_jobs", "base_snapshot_id")
    op.drop_column("indexing_jobs", "indexing_mode")

    op.drop_index("ix_webhook_deliveries_event_status", table_name="webhook_deliveries")
    op.drop_index("ix_webhook_deliveries_repo_received", table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")

    op.drop_column("files", "dependency_hints_json")

    op.drop_constraint("ck_snapshots_indexing_mode", "snapshots", type_="check")
    op.drop_table("snapshot_retention_pins")
    op.drop_column("snapshots", "graph_recompute_duration_ms")
    op.drop_column("snapshots", "diff_summary_json")
    op.drop_column("snapshots", "fallback_reason")
    op.drop_column("snapshots", "indexing_mode")
    op.drop_column("snapshots", "parent_snapshot_id")
