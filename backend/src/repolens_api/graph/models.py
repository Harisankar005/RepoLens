"""Typed dataclasses for Phase 4 dependency extraction and graph analysis."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

EdgeType = Literal["imports", "calls", "inherits", "implements"]
TargetKind = Literal["internal", "external", "unresolved"]
ResolutionStatus = Literal[
    "resolved_internal",
    "resolved_external",
    "ambiguous",
    "unresolved",
]
NodeType = Literal["file", "symbol", "external_module", "unresolved"]


@dataclass(frozen=True, slots=True)
class RawDependencyHint:
    """Intermediate per-file dependency hint extracted from a Tree-sitter AST."""

    edge_type: EdgeType
    source_file_path: str
    source_language: str
    source_symbol_qname: str | None
    target_identifier: str
    module_specifier: str | None
    member_name: str | None
    source_start_line: int
    source_end_line: int
    evidence_excerpt: str | None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GraphNodePersistInput:
    """Deterministic graph node prepared for atomic snapshot persistence."""

    node_key: str
    node_type: NodeType
    label: str
    qualified_name: str | None
    language: str | None
    file_path: str | None
    symbol_qualified_name: str | None
    start_line: int | None
    end_line: int | None
    is_external: bool
    is_unresolved: bool
    in_degree: int = 0
    out_degree: int = 0
    scc_id: str | None = None
    metadata_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GraphEdgePersistInput:
    """Deterministic deduplicated dependency edge prepared for snapshot persistence."""

    edge_uid: str
    source_node_key: str
    target_node_key: str
    source_file_path: str | None
    target_file_path: str | None
    source_symbol_qualified_name: str | None
    target_symbol_qualified_name: str | None
    edge_type: EdgeType
    target_kind: TargetKind
    resolution_status: ResolutionStatus
    confidence: float
    target_identifier: str
    source_start_line: int | None
    source_end_line: int | None
    evidence_excerpt: str | None
    metadata_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SnapshotGraphExtractionResult:
    """Complete deterministic dependency graph built for a single snapshot."""

    nodes: list[GraphNodePersistInput]
    edges: list[GraphEdgePersistInput]
    resolved_internal_count: int
    resolved_external_count: int
    unresolved_count: int
    ambiguous_count: int
    duplicate_edges_collapsed: int
    cycle_count: int = 0
    cyclic_node_count: int = 0
    file_cycle_count: int = 0
    symbol_cycle_count: int = 0
    hints_by_file: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GraphNodeView:
    """Serialized node view returned by graph analysis queries."""

    id: uuid.UUID
    node_key: str
    node_type: str
    label: str
    qualified_name: str | None
    language: str | None
    file_id: uuid.UUID | None
    symbol_id: uuid.UUID | None
    file_path: str | None
    start_line: int | None
    end_line: int | None
    is_external: bool
    is_unresolved: bool
    in_degree: int
    out_degree: int
    in_cycle: bool = False
    snapshot_in_cycle: bool = False
    scc_id: str | None = None
    depth: int = 0
    metadata_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GraphEdgeView:
    """Serialized edge view returned by graph analysis queries."""

    id: uuid.UUID
    edge_uid: str
    source_node_id: uuid.UUID
    target_node_id: uuid.UUID
    source_label: str
    target_label: str
    source_file_path: str | None
    target_file_path: str | None
    source_symbol_id: uuid.UUID | None
    target_symbol_id: uuid.UUID | None
    edge_type: str
    target_kind: str
    resolution_status: str
    confidence: float
    target_identifier: str
    source_start_line: int | None
    source_end_line: int | None
    evidence_excerpt: str | None
    in_cycle: bool = False
    metadata_json: dict[str, Any] = field(default_factory=dict)
