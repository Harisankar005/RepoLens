"""Phase 4 remediation: composite cross-snapshot integrity constraints and SCC metadata.

Revision ID: 0005_phase4_graph_integrity_scc
Revises: 0004_phase4_dependency_graph
Create Date: 2026-12-30 16:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_phase4_graph_integrity_scc"
down_revision: str | Sequence[str] | None = "0004_phase4_dependency_graph"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Precomputed snapshot-level SCC metadata columns (immutable once snapshot completes)
    op.add_column(
        "snapshots",
        sa.Column("graph_cycle_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_cyclic_node_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_file_cycle_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_symbol_cycle_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("graph_scc_computed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.add_column(
        "graph_nodes",
        sa.Column("scc_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_graph_nodes_snapshot_scc",
        "graph_nodes",
        ["snapshot_id", "scc_id"],
        postgresql_where=sa.text("scc_id IS NOT NULL"),
    )

    # 2. Composite unique targets enabling cross-snapshot / cross-repository FK enforcement
    op.create_unique_constraint("uq_snapshots_id_repo", "snapshots", ["id", "repository_id"])
    op.create_unique_constraint("uq_files_id_snapshot", "files", ["id", "snapshot_id"])
    op.create_unique_constraint("uq_symbols_id_snapshot", "symbols", ["id", "snapshot_id"])
    op.create_unique_constraint("uq_graph_nodes_id_snapshot", "graph_nodes", ["id", "snapshot_id"])

    # 3. Composite foreign keys on graph_nodes ensuring snapshot & repository isolation
    op.create_foreign_key(
        "fk_graph_nodes_snapshot_repo",
        "graph_nodes",
        "snapshots",
        ["snapshot_id", "repository_id"],
        ["id", "repository_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_graph_nodes_file_snapshot",
        "graph_nodes",
        "files",
        ["file_id", "snapshot_id"],
        ["id", "snapshot_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_graph_nodes_symbol_snapshot",
        "graph_nodes",
        "symbols",
        ["symbol_id", "snapshot_id"],
        ["id", "snapshot_id"],
        ondelete="CASCADE",
    )
    op.execute(
        "UPDATE graph_nodes SET node_type = 'symbol' "
        "WHERE node_type = 'unresolved' AND is_external = false AND is_unresolved = false "
        "AND node_key LIKE 'symbol:%';"
    )
    op.execute(
        "UPDATE graph_nodes SET is_unresolved = true "
        "WHERE node_type = 'unresolved' AND is_external = false AND is_unresolved = false;"
    )
    op.create_check_constraint(
        "ck_graph_nodes_kind_consistency",
        "graph_nodes",
        "(node_type = 'external_module' AND is_external AND NOT is_unresolved) "
        "OR (node_type = 'unresolved' AND is_unresolved AND NOT is_external) "
        "OR (node_type IN ('file', 'symbol') AND NOT is_external AND NOT is_unresolved)",
    )

    # 4. Composite foreign keys on graph_edges ensuring endpoints, files & symbols stay in-snapshot
    op.create_foreign_key(
        "fk_graph_edges_snapshot_repo",
        "graph_edges",
        "snapshots",
        ["snapshot_id", "repository_id"],
        ["id", "repository_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_graph_edges_source_node_snapshot",
        "graph_edges",
        "graph_nodes",
        ["source_node_id", "snapshot_id"],
        ["id", "snapshot_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_graph_edges_target_node_snapshot",
        "graph_edges",
        "graph_nodes",
        ["target_node_id", "snapshot_id"],
        ["id", "snapshot_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_graph_edges_source_file_snapshot",
        "graph_edges",
        "files",
        ["source_file_id", "snapshot_id"],
        ["id", "snapshot_id"],
        ondelete="CASCADE",
    )
    op.execute(
        "ALTER TABLE graph_edges ADD CONSTRAINT fk_graph_edges_target_file_snapshot "
        "FOREIGN KEY (target_file_id, snapshot_id) "
        "REFERENCES files (id, snapshot_id) ON DELETE SET NULL (target_file_id);"
    )
    op.execute(
        "ALTER TABLE graph_edges ADD CONSTRAINT fk_graph_edges_source_symbol_snapshot "
        "FOREIGN KEY (source_symbol_id, snapshot_id) "
        "REFERENCES symbols (id, snapshot_id) ON DELETE SET NULL (source_symbol_id);"
    )
    op.execute(
        "ALTER TABLE graph_edges ADD CONSTRAINT fk_graph_edges_target_symbol_snapshot "
        "FOREIGN KEY (target_symbol_id, snapshot_id) "
        "REFERENCES symbols (id, snapshot_id) ON DELETE SET NULL (target_symbol_id);"
    )


def downgrade() -> None:
    op.drop_constraint("fk_graph_edges_target_symbol_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_source_symbol_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_target_file_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_source_file_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_target_node_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_source_node_snapshot", "graph_edges", type_="foreignkey")
    op.drop_constraint("fk_graph_edges_snapshot_repo", "graph_edges", type_="foreignkey")

    op.drop_constraint("ck_graph_nodes_kind_consistency", "graph_nodes", type_="check")
    op.drop_constraint("fk_graph_nodes_symbol_snapshot", "graph_nodes", type_="foreignkey")
    op.drop_constraint("fk_graph_nodes_file_snapshot", "graph_nodes", type_="foreignkey")
    op.drop_constraint("fk_graph_nodes_snapshot_repo", "graph_nodes", type_="foreignkey")

    op.drop_constraint("uq_graph_nodes_id_snapshot", "graph_nodes", type_="unique")
    op.drop_constraint("uq_symbols_id_snapshot", "symbols", type_="unique")
    op.drop_constraint("uq_files_id_snapshot", "files", type_="unique")
    op.drop_constraint("uq_snapshots_id_repo", "snapshots", type_="unique")

    op.drop_index("ix_graph_nodes_snapshot_scc", table_name="graph_nodes")
    op.drop_column("graph_nodes", "scc_id")

    op.drop_column("snapshots", "graph_scc_computed")
    op.drop_column("snapshots", "graph_symbol_cycle_count")
    op.drop_column("snapshots", "graph_file_cycle_count")
    op.drop_column("snapshots", "graph_cyclic_node_count")
    op.drop_column("snapshots", "graph_cycle_count")
