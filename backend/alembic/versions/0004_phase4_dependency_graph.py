"""Phase 4 dependency graph nodes and edges with snapshot isolation.

Revision ID: 0004_phase4_dependency_graph
Revises: 0003_phase3_embeddings_search
Create Date: 2026-12-30 12:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_phase4_dependency_graph"
down_revision: str | Sequence[str] | None = "0003_phase3_embeddings_search"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "snapshots",
        sa.Column("graph_node_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_edge_count", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "graph_nodes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("node_key", sa.String(length=640), nullable=False),
        sa.Column("node_type", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=512), nullable=False),
        sa.Column("qualified_name", sa.String(length=512), nullable=True),
        sa.Column("language", sa.String(length=64), nullable=True),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("symbol_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("file_path", sa.String(length=1024), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=True),
        sa.Column("end_line", sa.Integer(), nullable=True),
        sa.Column("is_external", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_unresolved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("in_degree", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("out_degree", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "node_type IN ('file', 'symbol', 'external_module', 'unresolved')",
            name="ck_graph_nodes_type",
        ),
        sa.CheckConstraint(
            "in_degree >= 0 AND out_degree >= 0",
            name="ck_graph_nodes_degrees",
        ),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["file_id"], ["files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbols.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("snapshot_id", "node_key", name="uq_graph_nodes_snapshot_key"),
    )
    op.create_index(
        "ix_graph_nodes_snapshot_type",
        "graph_nodes",
        ["snapshot_id", "node_type"],
    )
    op.create_index(
        "ix_graph_nodes_snapshot_file",
        "graph_nodes",
        ["snapshot_id", "file_id"],
    )
    op.create_index(
        "ix_graph_nodes_snapshot_symbol",
        "graph_nodes",
        ["snapshot_id", "symbol_id"],
    )
    op.create_index(
        "ix_graph_nodes_snapshot_in_degree",
        "graph_nodes",
        ["snapshot_id", "in_degree"],
    )
    op.create_index(
        "ix_graph_nodes_repo_snapshot",
        "graph_nodes",
        ["repository_id", "snapshot_id"],
    )
    op.execute(
        "CREATE INDEX ix_graph_nodes_label_trgm ON graph_nodes USING gin (label gin_trgm_ops);"
    )

    op.create_table(
        "graph_edges",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("edge_uid", sa.String(length=64), nullable=False),
        sa.Column("source_node_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target_node_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_file_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("target_file_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_symbol_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("target_symbol_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("edge_type", sa.String(length=32), nullable=False),
        sa.Column("target_kind", sa.String(length=32), nullable=False),
        sa.Column("resolution_status", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("target_identifier", sa.String(length=512), nullable=False),
        sa.Column("source_start_line", sa.Integer(), nullable=True),
        sa.Column("source_end_line", sa.Integer(), nullable=True),
        sa.Column("evidence_excerpt", sa.Text(), nullable=True),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "edge_type IN ('imports', 'calls', 'inherits', 'implements')",
            name="ck_graph_edges_type",
        ),
        sa.CheckConstraint(
            "target_kind IN ('internal', 'external', 'unresolved')",
            name="ck_graph_edges_target_kind",
        ),
        sa.CheckConstraint(
            "resolution_status IN "
            "('resolved_internal', 'resolved_external', 'ambiguous', 'unresolved')",
            name="ck_graph_edges_resolution_status",
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_graph_edges_confidence",
        ),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_node_id"], ["graph_nodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_node_id"], ["graph_nodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_file_id"], ["files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_file_id"], ["files.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_symbol_id"], ["symbols.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["target_symbol_id"], ["symbols.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("snapshot_id", "edge_uid", name="uq_graph_edges_snapshot_uid"),
    )
    op.create_index(
        "ix_graph_edges_snapshot_source",
        "graph_edges",
        ["snapshot_id", "source_node_id"],
    )
    op.create_index(
        "ix_graph_edges_snapshot_target",
        "graph_edges",
        ["snapshot_id", "target_node_id"],
    )
    op.create_index(
        "ix_graph_edges_snapshot_type",
        "graph_edges",
        ["snapshot_id", "edge_type"],
    )
    op.create_index(
        "ix_graph_edges_snapshot_kind",
        "graph_edges",
        ["snapshot_id", "target_kind"],
    )
    op.create_index(
        "ix_graph_edges_snapshot_source_file",
        "graph_edges",
        ["snapshot_id", "source_file_id"],
    )
    op.create_index(
        "ix_graph_edges_snapshot_target_file",
        "graph_edges",
        ["snapshot_id", "target_file_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_graph_edges_snapshot_target_file", table_name="graph_edges")
    op.drop_index("ix_graph_edges_snapshot_source_file", table_name="graph_edges")
    op.drop_index("ix_graph_edges_snapshot_kind", table_name="graph_edges")
    op.drop_index("ix_graph_edges_snapshot_type", table_name="graph_edges")
    op.drop_index("ix_graph_edges_snapshot_target", table_name="graph_edges")
    op.drop_index("ix_graph_edges_snapshot_source", table_name="graph_edges")
    op.drop_table("graph_edges")

    op.execute("DROP INDEX IF EXISTS ix_graph_nodes_label_trgm;")
    op.drop_index("ix_graph_nodes_repo_snapshot", table_name="graph_nodes")
    op.drop_index("ix_graph_nodes_snapshot_in_degree", table_name="graph_nodes")
    op.drop_index("ix_graph_nodes_snapshot_symbol", table_name="graph_nodes")
    op.drop_index("ix_graph_nodes_snapshot_file", table_name="graph_nodes")
    op.drop_index("ix_graph_nodes_snapshot_type", table_name="graph_nodes")
    op.drop_table("graph_nodes")

    op.drop_column("snapshots", "graph_edge_count")
    op.drop_column("snapshots", "graph_node_count")
