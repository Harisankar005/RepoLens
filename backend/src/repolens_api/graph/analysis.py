"""Snapshot-scoped dependency graph analysis: bounded BFS, Tarjan SCC cycles, paths."""

from __future__ import annotations

import time
import uuid
from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, asc, desc, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from repolens_api.core.exceptions import NotFoundError
from repolens_api.db.models import GraphEdge, GraphNode, Snapshot
from repolens_api.graph.models import GraphEdgeView, GraphNodeView
from repolens_api.graph.scc import compute_sccs

STATIC_INFERENCE_DISCLAIMER = (
    "Potential impact inferred from static AST dependencies (imports, calls, inheritance, "
    "interface implementation). Runtime dynamic dispatch, reflection, dependency injection, "
    "or conditional execution is not executed or verified."
)

_SQL_IN_BATCH_SIZE = 100
_DEFAULT_EDGE_BATCH_SIZE = 150

EdgeCursor = tuple[float, str, str]


@dataclass(frozen=True, slots=True)
class GraphCycleComponent:
    """Single strongly connected dependency cycle within a snapshot."""

    cycle_id: str
    node_count: int
    edge_count: int
    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]
    nodes_truncated: bool = False
    edges_truncated: bool = False


@dataclass(frozen=True, slots=True)
class CycleDetectionResult:
    """Bounded Tarjan SCC cycle detection result for a snapshot."""

    snapshot_id: uuid.UUID
    components: list[GraphCycleComponent]
    total: int
    cyclic_node_ids: set[uuid.UUID]
    cycle_analysis_scope: Literal["full_snapshot"] = "full_snapshot"
    truncated: bool = False
    truncation_reason: str | None = None
    db_rows_fetched: int = 0


@dataclass(frozen=True, slots=True)
class GraphSummaryResult:
    """Snapshot-scoped graph summary metrics and top dependency hubs."""

    repository_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    total_nodes: int
    total_edges: int
    node_counts_by_type: dict[str, int]
    edge_counts_by_type: dict[str, int]
    edge_counts_by_target_kind: dict[str, int]
    resolution_counts: dict[str, int]
    cycle_count: int | None
    cyclic_node_count: int | None
    file_cycle_count: int | None
    symbol_cycle_count: int | None
    top_depended_files: list[GraphNodeView]
    top_depended_symbols: list[GraphNodeView]
    languages: dict[str, int]
    cycle_summary_precomputed: bool = False
    cycle_summary_truncated: bool = False
    cycle_summary_truncation_reason: str | None = None
    db_rows_fetched: int = 0


@dataclass(frozen=True, slots=True)
class NeighborhoodResult:
    """Bounded subgraph surrounding a focus node."""

    snapshot_id: uuid.UUID
    root_node: GraphNodeView | None
    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]
    depth: int
    direction: Literal["both", "outgoing", "incoming"]
    truncated: bool
    truncation_reason: str | None
    cycle_analysis_scope: Literal["local_subgraph"] = "local_subgraph"
    db_rows_fetched: int = 0


@dataclass(frozen=True, slots=True)
class DependencyListResult:
    """Direct and transitive dependency or dependent lookup result."""

    snapshot_id: uuid.UUID
    root_node: GraphNodeView
    direction: Literal["outgoing", "incoming"]
    depth: int
    total: int
    truncated: bool
    items: list[GraphNodeView]
    edges: list[GraphEdgeView]
    truncation_reason: str | None = None
    db_rows_fetched: int = 0


@dataclass(frozen=True, slots=True)
class ShortestPathResult:
    """Shortest directed dependency path between two nodes in a snapshot.

    Note: ``status="not_found"`` with ``termination_reason="max_depth_reached"`` means
    no path was found within the requested ``max_depth`` bound, not necessarily that
    no path exists at greater depth in the snapshot.
    """

    snapshot_id: uuid.UUID
    source_node: GraphNodeView
    target_node: GraphNodeView
    found: bool
    distance: int | None
    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]
    status: Literal["found", "not_found", "limit_reached"] = "not_found"
    truncated: bool = False
    termination_reason: str | None = None
    nodes_visited: int = 0
    edges_scanned: int = 0
    db_rows_fetched: int = 0


@dataclass(frozen=True, slots=True)
class ImpactAnalysisResult:
    """Static change-impact blast radius for a selected file or symbol."""

    snapshot_id: uuid.UUID
    target_node: GraphNodeView
    max_depth: int
    direct_dependents_count: int
    transitive_dependents_count: int
    affected_file_count: int
    total_internal_files: int
    blast_radius_ratio: float
    truncated: bool
    direct_dependents: list[GraphNodeView]
    transitive_dependents: list[GraphNodeView]
    edges: list[GraphEdgeView]
    disclaimer: str = STATIC_INFERENCE_DISCLAIMER
    truncation_reason: str | None = None
    db_rows_fetched: int = 0


def _apply_statement_timeout(session: Session, timeout_ms: int) -> None:
    if timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))


def _deadline_from_ms(timeout_ms: int) -> float | None:
    if timeout_ms <= 0:
        return None
    return time.perf_counter() + (timeout_ms / 1000.0)


def _deadline_exceeded(deadline: float | None) -> bool:
    return deadline is not None and time.perf_counter() >= deadline


def _to_node_view(
    node: GraphNode,
    *,
    in_cycle: bool = False,
    depth: int = 0,
) -> GraphNodeView:
    return GraphNodeView(
        id=node.id,
        node_key=node.node_key,
        node_type=node.node_type,
        label=node.label,
        qualified_name=node.qualified_name,
        language=node.language,
        file_id=node.file_id,
        symbol_id=node.symbol_id,
        file_path=node.file_path,
        start_line=node.start_line,
        end_line=node.end_line,
        is_external=node.is_external,
        is_unresolved=node.is_unresolved,
        in_degree=node.in_degree,
        out_degree=node.out_degree,
        in_cycle=in_cycle,
        snapshot_in_cycle=node.scc_id is not None,
        scc_id=node.scc_id,
        depth=depth,
        metadata_json=dict(node.metadata_json),
    )


def _hydrate_edge_views(
    edges: list[GraphEdge],
    *,
    nodes_by_id: Mapping[uuid.UUID, GraphNode],
    scc_by_node: Mapping[uuid.UUID, str] | None = None,
) -> list[GraphEdgeView]:
    scc_map = scc_by_node or {}
    views: list[GraphEdgeView] = []
    for e in edges:
        src_n = nodes_by_id.get(e.source_node_id)
        tgt_n = nodes_by_id.get(e.target_node_id)
        src_scc = scc_map.get(e.source_node_id)
        tgt_scc = scc_map.get(e.target_node_id)
        edge_in_cycle = (
            e.target_kind == "internal"
            and src_scc is not None
            and tgt_scc is not None
            and src_scc == tgt_scc
        )
        views.append(
            GraphEdgeView(
                id=e.id,
                edge_uid=e.edge_uid,
                source_node_id=e.source_node_id,
                target_node_id=e.target_node_id,
                source_label=src_n.label if src_n else str(e.source_node_id),
                target_label=tgt_n.label if tgt_n else e.target_identifier,
                source_file_path=src_n.file_path if src_n else None,
                target_file_path=tgt_n.file_path if tgt_n else None,
                source_symbol_id=e.source_symbol_id,
                target_symbol_id=e.target_symbol_id,
                edge_type=e.edge_type,
                target_kind=e.target_kind,
                resolution_status=e.resolution_status,
                confidence=e.confidence,
                target_identifier=e.target_identifier,
                source_start_line=e.source_start_line,
                source_end_line=e.source_end_line,
                evidence_excerpt=e.evidence_excerpt,
                in_cycle=edge_in_cycle,
                metadata_json=dict(e.metadata_json),
            )
        )
    return views


def resolve_graph_node(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_id: uuid.UUID | None = None,
    file_path: str | None = None,
    symbol_id: uuid.UUID | None = None,
) -> GraphNode:
    """Resolve a graph node strictly within a single snapshot."""
    if node_id is not None:
        node = session.scalar(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.id == node_id,
            )
        )
    elif symbol_id is not None:
        node = session.scalar(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.symbol_id == symbol_id,
                GraphNode.node_type == "symbol",
            )
        )
    elif file_path is not None:
        node = session.scalar(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.file_path == file_path,
                GraphNode.node_type == "file",
            )
        )
    else:
        node = None

    if node is None:
        raise NotFoundError(
            "Requested graph node was not found in the specified snapshot.",
            code="graph_node_not_found",
        )
    return node


def _compute_sccs(adj: Mapping[uuid.UUID, list[uuid.UUID]]) -> list[list[uuid.UUID]]:
    """Delegate Tarjan SCC computation to the shared iterative implementation."""
    return compute_sccs(adj, sort_key=str)


def _fetch_nodes_by_ids(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_ids: set[uuid.UUID] | list[uuid.UUID],
    deadline: float | None = None,
) -> tuple[dict[uuid.UUID, GraphNode], int]:
    """Fetch GraphNode rows in bounded IN-clause batches."""
    if not node_ids:
        return {}, 0
    ordered_ids = sorted(set(node_ids), key=str)
    result: dict[uuid.UUID, GraphNode] = {}
    rows_fetched = 0
    for idx in range(0, len(ordered_ids), _SQL_IN_BATCH_SIZE):
        if _deadline_exceeded(deadline):
            break
        batch = ordered_ids[idx : idx + _SQL_IN_BATCH_SIZE]
        rows = list(
            session.scalars(
                select(GraphNode).where(
                    GraphNode.snapshot_id == snapshot_id,
                    GraphNode.id.in_(batch),
                )
            )
        )
        rows_fetched += len(rows)
        for node in rows:
            result[node.id] = node
    return result, rows_fetched


def _edge_cursor_condition(cursor: EdgeCursor):  # type: ignore[no-untyped-def]
    conf, etype, euid = cursor
    return or_(
        GraphEdge.confidence < conf,
        and_(GraphEdge.confidence == conf, GraphEdge.edge_type > etype),
        and_(
            GraphEdge.confidence == conf,
            GraphEdge.edge_type == etype,
            GraphEdge.edge_uid > euid,
        ),
    )


def _fetch_adjacent_edges(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    frontier_ids: list[uuid.UUID],
    direction: Literal["both", "outgoing", "incoming"],
    edge_types: list[str] | None,
    include_external: bool,
    include_unresolved: bool,
    limit: int | None = None,
    cursor: EdgeCursor | None = None,
    deadline: float | None = None,
) -> tuple[list[GraphEdge], bool, int]:
    """Fetch adjacent edges with chunked IN clauses, SQL LIMIT, and keyset cursor pagination."""
    if not frontier_ids:
        return [], False, 0

    ordered_frontier = sorted(set(frontier_ids), key=str)
    fetch_limit = max(1, limit) if limit is not None else None
    per_query_limit = (fetch_limit + 1) if fetch_limit is not None else None

    directions_to_query: list[Literal["outgoing", "incoming"]] = (
        ["outgoing", "incoming"] if direction == "both" else [direction]
    )

    merged_by_id: dict[uuid.UUID, GraphEdge] = {}
    rows_fetched = 0
    saw_more = False

    for idx in range(0, len(ordered_frontier), _SQL_IN_BATCH_SIZE):
        if _deadline_exceeded(deadline):
            saw_more = True
            break
        batch = ordered_frontier[idx : idx + _SQL_IN_BATCH_SIZE]
        for sub_dir in directions_to_query:
            if _deadline_exceeded(deadline):
                saw_more = True
                break
            dir_cond = (
                GraphEdge.source_node_id.in_(batch)
                if sub_dir == "outgoing"
                else GraphEdge.target_node_id.in_(batch)
            )
            stmt = select(GraphEdge).where(GraphEdge.snapshot_id == snapshot_id, dir_cond)
            if edge_types:
                stmt = stmt.where(GraphEdge.edge_type.in_(edge_types))
            if not include_external:
                stmt = stmt.where(GraphEdge.target_kind != "external")
            if not include_unresolved:
                stmt = stmt.where(GraphEdge.target_kind != "unresolved")
            if cursor is not None:
                stmt = stmt.where(_edge_cursor_condition(cursor))
            stmt = stmt.order_by(
                desc(GraphEdge.confidence),
                asc(GraphEdge.edge_type),
                asc(GraphEdge.edge_uid),
            )
            if per_query_limit is not None:
                stmt = stmt.limit(per_query_limit)

            rows = list(session.scalars(stmt))
            rows_fetched += len(rows)
            if per_query_limit is not None and len(rows) > fetch_limit:  # type: ignore[operator]
                saw_more = True
                rows = rows[:fetch_limit]
            for edge in rows:
                merged_by_id[edge.id] = edge

    ordered = sorted(
        merged_by_id.values(),
        key=lambda e: (-e.confidence, e.edge_type, e.edge_uid),
    )
    if fetch_limit is not None and len(ordered) > fetch_limit:
        saw_more = True
        ordered = ordered[:fetch_limit]
    return ordered, saw_more, rows_fetched


def _load_snapshot_internal_adjacency(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    edge_types: list[str] | None = None,
    node_type: str | None = None,
    max_scan_edges: int = 50000,
    deadline: float | None = None,
) -> tuple[dict[uuid.UUID, list[uuid.UUID]], bool, str | None, int]:
    """Load lightweight internal (source, target) UUID pairs up to max_scan_edges."""
    rows_fetched = 0
    truncated = False
    truncation_reason: str | None = None

    type_node_ids: set[uuid.UUID] | None = None
    if node_type:
        type_ids_list = list(
            session.scalars(
                select(GraphNode.id).where(
                    GraphNode.snapshot_id == snapshot_id,
                    GraphNode.node_type == node_type,
                )
            )
        )
        rows_fetched += len(type_ids_list)
        if not type_ids_list:
            return {}, False, None, rows_fetched
        type_node_ids = set(type_ids_list)

    collected_pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
    scanned_rows = 0

    if type_node_ids is not None and len(type_node_ids) <= 2000:
        ordered_type_ids = sorted(type_node_ids, key=str)
        tgt_node = aliased(GraphNode)
        for idx in range(0, len(ordered_type_ids), _SQL_IN_BATCH_SIZE):
            if _deadline_exceeded(deadline):
                truncated = True
                truncation_reason = "Cycle detection exceeded execution time budget."
                break
            rem = max_scan_edges - scanned_rows + 1
            if rem <= 1:
                truncated = True
                truncation_reason = f"Cycle scan reached internal edge limit ({max_scan_edges})."
                break
            batch = ordered_type_ids[idx : idx + _SQL_IN_BATCH_SIZE]
            stmt = (
                select(GraphEdge.source_node_id, GraphEdge.target_node_id)
                .join(
                    tgt_node,
                    and_(
                        tgt_node.id == GraphEdge.target_node_id,
                        tgt_node.snapshot_id == snapshot_id,
                    ),
                )
                .where(
                    GraphEdge.snapshot_id == snapshot_id,
                    GraphEdge.target_kind == "internal",
                    GraphEdge.source_node_id.in_(batch),
                    tgt_node.node_type == node_type,
                )
            )
            if edge_types:
                stmt = stmt.where(GraphEdge.edge_type.in_(edge_types))
            stmt = stmt.limit(rem)
            batch_rows = session.execute(stmt).all()
            rows_fetched += len(batch_rows)
            scanned_rows += len(batch_rows)
            if scanned_rows > max_scan_edges:
                keep = max(0, len(batch_rows) - (scanned_rows - max_scan_edges))
                batch_rows = batch_rows[:keep]
                truncated = True
                truncation_reason = f"Cycle scan reached internal edge limit ({max_scan_edges})."
            for src_id, tgt_id in batch_rows:
                if tgt_id in type_node_ids:
                    collected_pairs.append((src_id, tgt_id))
            if truncated:
                break
    else:
        if node_type is not None:
            src_node = aliased(GraphNode)
            tgt_node = aliased(GraphNode)
            stmt = (
                select(GraphEdge.source_node_id, GraphEdge.target_node_id)
                .join(
                    src_node,
                    and_(
                        src_node.id == GraphEdge.source_node_id,
                        src_node.snapshot_id == snapshot_id,
                    ),
                )
                .join(
                    tgt_node,
                    and_(
                        tgt_node.id == GraphEdge.target_node_id,
                        tgt_node.snapshot_id == snapshot_id,
                    ),
                )
                .where(
                    GraphEdge.snapshot_id == snapshot_id,
                    GraphEdge.target_kind == "internal",
                    src_node.node_type == node_type,
                    tgt_node.node_type == node_type,
                )
            )
        else:
            stmt = select(GraphEdge.source_node_id, GraphEdge.target_node_id).where(
                GraphEdge.snapshot_id == snapshot_id,
                GraphEdge.target_kind == "internal",
            )
        if edge_types:
            stmt = stmt.where(GraphEdge.edge_type.in_(edge_types))
        stmt = stmt.limit(max_scan_edges + 1)
        rows = session.execute(stmt).all()
        rows_fetched += len(rows)
        if len(rows) > max_scan_edges:
            rows = rows[:max_scan_edges]
            truncated = True
            truncation_reason = f"Cycle scan reached internal edge limit ({max_scan_edges})."
        elif _deadline_exceeded(deadline):
            truncated = True
            truncation_reason = "Cycle detection exceeded execution time budget."
        for src_id, tgt_id in rows:
            if type_node_ids is None or (src_id in type_node_ids and tgt_id in type_node_ids):
                collected_pairs.append((src_id, tgt_id))

    adj: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for src_id, tgt_id in collected_pairs:
        adj[src_id].append(tgt_id)
        adj.setdefault(tgt_id, [])
    for k in adj:
        adj[k] = sorted(set(adj[k]), key=str)

    return adj, truncated, truncation_reason, rows_fetched


def detect_cycles_bounded(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_type: str | None = None,
    edge_types: list[str] | None = None,
    limit: int = 25,
    offset: int = 0,
    max_scan_edges: int = 50000,
    max_nodes_per_component: int = 50,
    max_edges_per_component: int = 120,
    timeout_ms: int = 3000,
) -> CycleDetectionResult:
    """Detect strongly connected dependency cycles with bounded memory and response size."""
    _apply_statement_timeout(session, timeout_ms)
    deadline = _deadline_from_ms(timeout_ms)

    adj, scan_truncated, scan_reason, rows_fetched = _load_snapshot_internal_adjacency(
        session,
        snapshot_id=snapshot_id,
        edge_types=edge_types,
        node_type=node_type,
        max_scan_edges=max_scan_edges,
        deadline=deadline,
    )
    if not adj:
        return CycleDetectionResult(
            snapshot_id=snapshot_id,
            components=[],
            total=0,
            cyclic_node_ids=set(),
            truncated=scan_truncated,
            truncation_reason=scan_reason,
            db_rows_fetched=rows_fetched,
        )

    sccs = _compute_sccs(adj)
    cyclic_node_ids = {nid for comp in sccs for nid in comp}
    total = len(sccs)
    sliced = sccs[offset : offset + limit] if limit > 0 else []

    if not sliced:
        return CycleDetectionResult(
            snapshot_id=snapshot_id,
            components=[],
            total=total,
            cyclic_node_ids=cyclic_node_ids,
            truncated=scan_truncated,
            truncation_reason=scan_reason,
            db_rows_fetched=rows_fetched,
        )

    # Hydrate only the sliced components' capped node IDs (avoid loading entire snapshot)
    capped_ids_per_comp: list[list[uuid.UUID]] = []
    nodes_needed: set[uuid.UUID] = set()
    for comp_ids in sliced:
        capped = comp_ids[:max_nodes_per_component]
        capped_ids_per_comp.append(capped)
        nodes_needed.update(capped)

    nodes_by_id, node_rows_fetched = _fetch_nodes_by_ids(
        session, snapshot_id=snapshot_id, node_ids=nodes_needed, deadline=deadline
    )
    rows_fetched += node_rows_fetched

    results: list[GraphCycleComponent] = []
    any_comp_truncated = scan_truncated
    trunc_reasons: list[str] = [scan_reason] if scan_reason else []

    for idx, (full_comp_ids, capped_ids) in enumerate(
        zip(sliced, capped_ids_per_comp, strict=True),
        start=offset + 1,
    ):
        if _deadline_exceeded(deadline):
            any_comp_truncated = True
            trunc_reasons.append("Cycle component hydration exceeded execution time budget.")
            break

        comp_set = set(full_comp_ids)
        nodes_truncated = len(full_comp_ids) > len(capped_ids)
        comp_nodes = [
            _to_node_view(nodes_by_id[nid], in_cycle=True)
            for nid in sorted(
                capped_ids,
                key=lambda i: nodes_by_id[i].node_key if i in nodes_by_id else str(i),
            )
            if nid in nodes_by_id
        ]

        # Fetch bounded edges within the capped component nodes
        comp_edges_raw: list[GraphEdge] = []
        edges_truncated = False
        if len(capped_ids) <= _SQL_IN_BATCH_SIZE:
            edge_stmt = select(GraphEdge).where(
                GraphEdge.snapshot_id == snapshot_id,
                GraphEdge.target_kind == "internal",
                GraphEdge.source_node_id.in_(capped_ids),
                GraphEdge.target_node_id.in_(capped_ids),
            )
            if edge_types:
                edge_stmt = edge_stmt.where(GraphEdge.edge_type.in_(edge_types))
            edge_stmt = edge_stmt.order_by(asc(GraphEdge.edge_type), asc(GraphEdge.edge_uid)).limit(
                max_edges_per_component + 1
            )
            fetched_edges = list(session.scalars(edge_stmt))
            rows_fetched += len(fetched_edges)
            if len(fetched_edges) > max_edges_per_component:
                edges_truncated = True
                fetched_edges = fetched_edges[:max_edges_per_component]
            comp_edges_raw = fetched_edges
        else:
            # Chunked bounded fetch when max_nodes_per_component > _SQL_IN_BATCH_SIZE
            seen_edges: dict[uuid.UUID, GraphEdge] = {}
            for c_idx in range(0, len(capped_ids), _SQL_IN_BATCH_SIZE):
                if len(seen_edges) >= max_edges_per_component or _deadline_exceeded(deadline):
                    edges_truncated = True
                    break
                src_chunk = capped_ids[c_idx : c_idx + _SQL_IN_BATCH_SIZE]
                for t_idx in range(0, len(capped_ids), _SQL_IN_BATCH_SIZE):
                    tgt_chunk = capped_ids[t_idx : t_idx + _SQL_IN_BATCH_SIZE]
                    rem = max_edges_per_component - len(seen_edges) + 1
                    edge_stmt = select(GraphEdge).where(
                        GraphEdge.snapshot_id == snapshot_id,
                        GraphEdge.target_kind == "internal",
                        GraphEdge.source_node_id.in_(src_chunk),
                        GraphEdge.target_node_id.in_(tgt_chunk),
                    )
                    if edge_types:
                        edge_stmt = edge_stmt.where(GraphEdge.edge_type.in_(edge_types))
                    edge_stmt = edge_stmt.order_by(
                        asc(GraphEdge.edge_type), asc(GraphEdge.edge_uid)
                    ).limit(rem)
                    chunk_rows = list(session.scalars(edge_stmt))
                    rows_fetched += len(chunk_rows)
                    for row in chunk_rows:
                        if len(seen_edges) >= max_edges_per_component:
                            edges_truncated = True
                            break
                        seen_edges[row.id] = row
                    if edges_truncated:
                        break
            comp_edges_raw = sorted(seen_edges.values(), key=lambda e: (e.edge_type, e.edge_uid))

        if nodes_truncated or edges_truncated:
            any_comp_truncated = True

        cycle_label = f"scc-{idx}"
        scc_by_node = {nid: cycle_label for nid in comp_set}
        comp_edges = _hydrate_edge_views(
            comp_edges_raw, nodes_by_id=nodes_by_id, scc_by_node=scc_by_node
        )
        true_edge_count = sum(len(adj.get(u, ())) for u in full_comp_ids)
        results.append(
            GraphCycleComponent(
                cycle_id=cycle_label,
                node_count=len(full_comp_ids),
                edge_count=max(true_edge_count, len(comp_edges)),
                nodes=comp_nodes,
                edges=comp_edges,
                nodes_truncated=nodes_truncated,
                edges_truncated=edges_truncated or nodes_truncated,
            )
        )

    if any_comp_truncated and not trunc_reasons:
        trunc_reasons.append(
            f"Large cycle component payloads capped at {max_nodes_per_component} nodes "
            f"and {max_edges_per_component} edges per cycle."
        )

    return CycleDetectionResult(
        snapshot_id=snapshot_id,
        components=results,
        total=total,
        cyclic_node_ids=cyclic_node_ids,
        truncated=any_comp_truncated,
        truncation_reason=" ".join(trunc_reasons) if trunc_reasons else None,
        db_rows_fetched=rows_fetched,
    )


def detect_cycles(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_type: str | None = None,
    edge_types: list[str] | None = None,
    limit: int = 25,
    offset: int = 0,
    max_scan_edges: int = 50000,
    max_nodes_per_component: int = 50,
    max_edges_per_component: int = 120,
    timeout_ms: int = 3000,
) -> tuple[list[GraphCycleComponent], int, set[uuid.UUID]]:
    """Backwards-compatible wrapper returning (components, total, cyclic_node_ids)."""
    res = detect_cycles_bounded(
        session,
        snapshot_id=snapshot_id,
        node_type=node_type,
        edge_types=edge_types,
        limit=limit,
        offset=offset,
        max_scan_edges=max_scan_edges,
        max_nodes_per_component=max_nodes_per_component,
        max_edges_per_component=max_edges_per_component,
        timeout_ms=timeout_ms,
    )
    return res.components, res.total, res.cyclic_node_ids


def get_graph_summary(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    timeout_ms: int = 3000,
) -> GraphSummaryResult:
    """Compute snapshot graph summary using precomputed SCC metadata when available."""
    _apply_statement_timeout(session, timeout_ms)
    rows_fetched = 0

    node_type_rows = session.execute(
        select(GraphNode.node_type, func.count(GraphNode.id))
        .where(GraphNode.snapshot_id == snapshot_id)
        .group_by(GraphNode.node_type)
    ).all()
    rows_fetched += len(node_type_rows)
    node_counts = {str(r[0]): int(r[1]) for r in node_type_rows}
    total_nodes = sum(node_counts.values())

    edge_type_rows = session.execute(
        select(GraphEdge.edge_type, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.edge_type)
    ).all()
    rows_fetched += len(edge_type_rows)
    edge_counts = {str(r[0]): int(r[1]) for r in edge_type_rows}

    kind_rows = session.execute(
        select(GraphEdge.target_kind, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.target_kind)
    ).all()
    rows_fetched += len(kind_rows)
    kind_counts = {str(r[0]): int(r[1]) for r in kind_rows}

    res_rows = session.execute(
        select(GraphEdge.resolution_status, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.resolution_status)
    ).all()
    rows_fetched += len(res_rows)
    res_counts = {str(r[0]): int(r[1]) for r in res_rows}
    total_edges = sum(edge_counts.values())

    lang_rows = session.execute(
        select(GraphNode.language, func.count(GraphNode.id))
        .where(
            GraphNode.snapshot_id == snapshot_id,
            GraphNode.is_external.is_(False),
            GraphNode.is_unresolved.is_(False),
            GraphNode.language.is_not(None),
        )
        .group_by(GraphNode.language)
    ).all()
    rows_fetched += len(lang_rows)
    languages = {str(r[0]): int(r[1]) for r in lang_rows}

    snap = session.get(Snapshot, snapshot_id)
    cycle_summary_truncated = False
    cycle_summary_truncation_reason: str | None = None
    if snap is not None and snap.graph_scc_computed:
        precomputed = True
        cycle_count: int | None = snap.graph_cycle_count
        cyclic_node_count: int | None = snap.graph_cyclic_node_count
        file_cycle_count: int | None = snap.graph_file_cycle_count
        symbol_cycle_count: int | None = snap.graph_symbol_cycle_count
        cyclic_ids: set[uuid.UUID] = set()
    else:
        precomputed = False
        full_cyc = detect_cycles_bounded(
            session,
            snapshot_id=snapshot_id,
            limit=0,
            offset=0,
            timeout_ms=timeout_ms,
        )
        file_cyc = detect_cycles_bounded(
            session,
            snapshot_id=snapshot_id,
            node_type="file",
            limit=0,
            offset=0,
            timeout_ms=timeout_ms,
        )
        sym_cyc = detect_cycles_bounded(
            session,
            snapshot_id=snapshot_id,
            node_type="symbol",
            limit=0,
            offset=0,
            timeout_ms=timeout_ms,
        )
        cycle_count = None if full_cyc.truncated else full_cyc.total
        cyclic_ids = full_cyc.cyclic_node_ids
        cyclic_node_count = None if full_cyc.truncated else len(cyclic_ids)
        file_cycle_count = None if file_cyc.truncated else file_cyc.total
        symbol_cycle_count = None if sym_cyc.truncated else sym_cyc.total
        cycle_summary_truncated = full_cyc.truncated or file_cyc.truncated or sym_cyc.truncated
        if cycle_summary_truncated:
            reasons: list[str] = []
            for cyc_res in (full_cyc, file_cyc, sym_cyc):
                if (
                    cyc_res.truncated
                    and cyc_res.truncation_reason
                    and cyc_res.truncation_reason not in reasons
                ):
                    reasons.append(cyc_res.truncation_reason)
            cycle_summary_truncation_reason = (
                " ".join(reasons)
                if reasons
                else "Legacy cycle scan was truncated; exact cycle counts are unknown."
            )
        rows_fetched += (
            full_cyc.db_rows_fetched + file_cyc.db_rows_fetched + sym_cyc.db_rows_fetched
        )

    top_files_orm = list(
        session.scalars(
            select(GraphNode)
            .where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.node_type == "file",
            )
            .order_by(desc(GraphNode.in_degree), desc(GraphNode.out_degree), asc(GraphNode.label))
            .limit(10)
        )
    )
    top_symbols_orm = list(
        session.scalars(
            select(GraphNode)
            .where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.node_type == "symbol",
            )
            .order_by(desc(GraphNode.in_degree), desc(GraphNode.out_degree), asc(GraphNode.label))
            .limit(10)
        )
    )
    rows_fetched += len(top_files_orm) + len(top_symbols_orm)

    return GraphSummaryResult(
        repository_id=repository_id,
        snapshot_id=snapshot_id,
        commit_sha=commit_sha,
        total_nodes=total_nodes,
        total_edges=total_edges,
        node_counts_by_type=node_counts,
        edge_counts_by_type=edge_counts,
        edge_counts_by_target_kind=kind_counts,
        resolution_counts=res_counts,
        cycle_count=cycle_count,
        cyclic_node_count=cyclic_node_count,
        file_cycle_count=file_cycle_count,
        symbol_cycle_count=symbol_cycle_count,
        top_depended_files=[
            _to_node_view(
                n,
                in_cycle=(n.scc_id is not None) if precomputed else (n.id in cyclic_ids),
            )
            for n in top_files_orm
        ],
        top_depended_symbols=[
            _to_node_view(
                n,
                in_cycle=(n.scc_id is not None) if precomputed else (n.id in cyclic_ids),
            )
            for n in top_symbols_orm
        ],
        languages=languages,
        cycle_summary_precomputed=precomputed,
        cycle_summary_truncated=cycle_summary_truncated,
        cycle_summary_truncation_reason=cycle_summary_truncation_reason,
        db_rows_fetched=rows_fetched,
    )


def list_graph_nodes(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    q: str | None = None,
    node_type: str | None = None,
    language: str | None = None,
    include_external: bool = True,
    include_unresolved: bool = True,
    limit: int = 50,
    offset: int = 0,
    timeout_ms: int = 3000,
) -> tuple[list[GraphNodeView], int]:
    """Search and paginate dependency graph nodes within a snapshot."""
    _apply_statement_timeout(session, timeout_ms)
    base = select(GraphNode).where(GraphNode.snapshot_id == snapshot_id)
    count_q = select(func.count(GraphNode.id)).where(GraphNode.snapshot_id == snapshot_id)

    if node_type:
        base = base.where(GraphNode.node_type == node_type)
        count_q = count_q.where(GraphNode.node_type == node_type)
    if language:
        base = base.where(GraphNode.language == language)
        count_q = count_q.where(GraphNode.language == language)
    if not include_external:
        base = base.where(GraphNode.is_external.is_(False))
        count_q = count_q.where(GraphNode.is_external.is_(False))
    if not include_unresolved:
        base = base.where(GraphNode.is_unresolved.is_(False))
        count_q = count_q.where(GraphNode.is_unresolved.is_(False))
    if q and q.strip():
        pat = f"%{q.strip()}%"
        cond = or_(
            GraphNode.label.ilike(pat),
            GraphNode.qualified_name.ilike(pat),
            GraphNode.file_path.ilike(pat),
        )
        base = base.where(cond)
        count_q = count_q.where(cond)

    total = int(session.scalar(count_q) or 0)
    rows = list(
        session.scalars(
            base.order_by(
                asc(GraphNode.is_external),
                asc(GraphNode.is_unresolved),
                desc(GraphNode.in_degree + GraphNode.out_degree),
                asc(GraphNode.label),
            )
            .limit(limit)
            .offset(offset)
        )
    )
    return [_to_node_view(n, in_cycle=(n.scc_id is not None)) for n in rows], total


def _scc_map_from_components(sccs: list[list[uuid.UUID]]) -> dict[uuid.UUID, str]:
    scc_by_node: dict[uuid.UUID, str] = {}
    for idx, comp in enumerate(sccs, start=1):
        label = f"local-scc-{idx}"
        for nid in comp:
            scc_by_node[nid] = label
    return scc_by_node


def explore_neighborhood(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    root_node_id: uuid.UUID | None = None,
    file_path: str | None = None,
    symbol_id: uuid.UUID | None = None,
    direction: Literal["both", "outgoing", "incoming"] = "both",
    depth: int = 2,
    edge_types: list[str] | None = None,
    language: str | None = None,
    include_external: bool = True,
    include_unresolved: bool = True,
    max_nodes: int = 120,
    max_edges: int = 300,
    timeout_ms: int = 3000,
) -> NeighborhoodResult:
    """Explore a strictly bounded BFS neighborhood using paginated DB fetches."""
    _apply_statement_timeout(session, timeout_ms)
    deadline = _deadline_from_ms(timeout_ms)
    rows_fetched = 0

    root: GraphNode | None
    if root_node_id is not None or file_path is not None or symbol_id is not None:
        root = resolve_graph_node(
            session,
            snapshot_id=snapshot_id,
            node_id=root_node_id,
            file_path=file_path,
            symbol_id=symbol_id,
        )
        rows_fetched += 1
    else:
        hub_q = select(GraphNode).where(
            GraphNode.snapshot_id == snapshot_id,
            GraphNode.is_external.is_(False),
            GraphNode.is_unresolved.is_(False),
        )
        if language:
            hub_q = hub_q.where(GraphNode.language == language)
        root = session.scalar(
            hub_q.order_by(
                desc(GraphNode.node_type == "file"),
                desc(GraphNode.in_degree),
                desc(GraphNode.out_degree),
                asc(GraphNode.label),
            ).limit(1)
        )
        if root is None:
            return NeighborhoodResult(
                snapshot_id=snapshot_id,
                root_node=None,
                nodes=[],
                edges=[],
                depth=depth,
                direction=direction,
                truncated=False,
                truncation_reason=None,
                db_rows_fetched=rows_fetched,
            )
        rows_fetched += 1

    depth_by_id: dict[uuid.UUID, int] = {root.id: 0}
    nodes_by_id: dict[uuid.UUID, GraphNode] = {root.id: root}
    collected_edges: dict[uuid.UUID, GraphEdge] = {}
    frontier: list[uuid.UUID] = [root.id]
    truncated = False
    truncation_reason: str | None = None
    max_scanned_edges = max(max_edges * 4, 1000)
    total_edges_scanned = 0

    for hop in range(1, depth + 1):
        if _deadline_exceeded(deadline):
            truncated = True
            truncation_reason = f"Execution time budget ({timeout_ms} ms) exceeded at hop {hop}."
            break
        if not frontier:
            break
        if len(nodes_by_id) >= max_nodes or len(collected_edges) >= max_edges:
            truncated = True
            truncation_reason = "Reached bounded node or edge limit."
            break

        next_frontier: list[uuid.UUID] = []
        cursor: EdgeCursor | None = None

        while True:
            if _deadline_exceeded(deadline):
                truncated = True
                truncation_reason = (
                    f"Execution time budget ({timeout_ms} ms) exceeded at hop {hop}."
                )
                break
            rem_edges = max_edges - len(collected_edges)
            rem_nodes = max_nodes - len(nodes_by_id)
            if rem_edges <= 0:
                truncated = True
                truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                break
            if total_edges_scanned >= max_scanned_edges:
                truncated = True
                truncation_reason = f"Edge scan budget ({max_scanned_edges}) reached at hop {hop}."
                break

            batch_cap = (
                min(rem_edges, _DEFAULT_EDGE_BATCH_SIZE)
                if language
                else min(rem_edges, max(rem_nodes * 4, 50), _DEFAULT_EDGE_BATCH_SIZE)
            )
            batch_edges, has_more, fetched_cnt = _fetch_adjacent_edges(
                session,
                snapshot_id=snapshot_id,
                frontier_ids=frontier,
                direction=direction,
                edge_types=edge_types,
                include_external=include_external,
                include_unresolved=include_unresolved,
                limit=batch_cap,
                cursor=cursor,
                deadline=deadline,
            )
            rows_fetched += fetched_cnt
            total_edges_scanned += len(batch_edges)
            if not batch_edges:
                break

            last_e = batch_edges[-1]
            cursor = (last_e.confidence, last_e.edge_type, last_e.edge_uid)

            new_node_ids = {
                nid
                for e in batch_edges
                for nid in (e.source_node_id, e.target_node_id)
                if nid not in nodes_by_id
            }
            fetched_map, n_rows = _fetch_nodes_by_ids(
                session, snapshot_id=snapshot_id, node_ids=new_node_ids, deadline=deadline
            )
            rows_fetched += n_rows

            for e in batch_edges:
                if len(collected_edges) >= max_edges:
                    truncated = True
                    truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                    break

                src_node = nodes_by_id.get(e.source_node_id) or fetched_map.get(e.source_node_id)
                tgt_node = nodes_by_id.get(e.target_node_id) or fetched_map.get(e.target_node_id)
                if src_node is None or tgt_node is None:
                    continue
                if language and any(
                    not n.is_external and not n.is_unresolved and n.language != language
                    for n in (src_node, tgt_node)
                    if n.id != root.id
                ):
                    continue

                node_cap_hit = False
                for n in (src_node, tgt_node):
                    if n.id not in nodes_by_id:
                        if len(nodes_by_id) >= max_nodes:
                            truncated = True
                            truncation_reason = f"Node limit ({max_nodes}) reached at hop {hop}."
                            node_cap_hit = True
                            break
                        nodes_by_id[n.id] = n
                        depth_by_id[n.id] = hop
                        next_frontier.append(n.id)
                if node_cap_hit:
                    break
                if e.source_node_id in nodes_by_id and e.target_node_id in nodes_by_id:
                    collected_edges[e.id] = e

            if truncated or not has_more:
                if has_more and not truncated:
                    truncated = True
                    truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                break

        if truncated:
            break
        frontier = next_frontier

    # Compute local SCC membership strictly per SCC component over collected internal edges
    local_adj: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for e in collected_edges.values():
        if e.target_kind == "internal":
            local_adj[e.source_node_id].append(e.target_node_id)
            local_adj.setdefault(e.target_node_id, [])
    for k in local_adj:
        local_adj[k] = sorted(set(local_adj[k]), key=str)

    local_sccs = _compute_sccs(local_adj)
    local_scc_by_node = _scc_map_from_components(local_sccs)

    ordered_nodes = [
        _to_node_view(
            n,
            in_cycle=(n.id in local_scc_by_node),
            depth=depth_by_id.get(n.id, 0),
        )
        for n in sorted(
            nodes_by_id.values(),
            key=lambda item: (depth_by_id.get(item.id, 0), -item.in_degree, item.label),
        )
    ]
    ordered_edges = _hydrate_edge_views(
        sorted(collected_edges.values(), key=lambda item: (item.edge_type, item.edge_uid)),
        nodes_by_id=nodes_by_id,
        scc_by_node=local_scc_by_node,
    )
    root_view = _to_node_view(root, in_cycle=(root.id in local_scc_by_node), depth=0)

    return NeighborhoodResult(
        snapshot_id=snapshot_id,
        root_node=root_view,
        nodes=ordered_nodes,
        edges=ordered_edges,
        depth=depth,
        direction=direction,
        truncated=truncated,
        truncation_reason=truncation_reason,
        cycle_analysis_scope="local_subgraph",
        db_rows_fetched=rows_fetched,
    )


def get_node_dependencies_or_dependents(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_id: uuid.UUID | None = None,
    file_path: str | None = None,
    symbol_id: uuid.UUID | None = None,
    direction: Literal["outgoing", "incoming"],
    depth: int = 1,
    edge_types: list[str] | None = None,
    include_external: bool = True,
    include_unresolved: bool = True,
    limit: int = 50,
    offset: int = 0,
    max_nodes: int = 250,
    max_edges: int = 600,
    timeout_ms: int = 3000,
) -> DependencyListResult:
    """List direct and transitive dependencies or dependents with strict DB bounds."""
    _apply_statement_timeout(session, timeout_ms)
    deadline = _deadline_from_ms(timeout_ms)
    root = resolve_graph_node(
        session,
        snapshot_id=snapshot_id,
        node_id=node_id,
        file_path=file_path,
        symbol_id=symbol_id,
    )
    rows_fetched = 1

    visited_depth: dict[uuid.UUID, int] = {root.id: 0}
    nodes_by_id: dict[uuid.UUID, GraphNode] = {root.id: root}
    edges_by_id: dict[uuid.UUID, GraphEdge] = {}
    frontier = [root.id]
    truncated = False
    truncation_reason: str | None = None

    for hop in range(1, depth + 1):
        if _deadline_exceeded(deadline):
            truncated = True
            truncation_reason = f"Execution time budget ({timeout_ms} ms) exceeded at hop {hop}."
            break
        if not frontier:
            break
        if len(visited_depth) >= max_nodes or len(edges_by_id) >= max_edges:
            truncated = True
            truncation_reason = "Reached bounded node or edge limit."
            break

        next_frontier: list[uuid.UUID] = []
        cursor: EdgeCursor | None = None

        while True:
            if _deadline_exceeded(deadline):
                truncated = True
                truncation_reason = (
                    f"Execution time budget ({timeout_ms} ms) exceeded at hop {hop}."
                )
                break
            rem_edges = max_edges - len(edges_by_id)
            rem_nodes = max_nodes - len(visited_depth)
            if rem_edges <= 0:
                truncated = True
                truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                break
            if rem_nodes <= 0:
                truncated = True
                truncation_reason = f"Node limit ({max_nodes}) reached at hop {hop}."
                break

            batch_cap = min(rem_edges, max(rem_nodes * 4, 50), _DEFAULT_EDGE_BATCH_SIZE)
            cand_edges, has_more, fetched_cnt = _fetch_adjacent_edges(
                session,
                snapshot_id=snapshot_id,
                frontier_ids=frontier,
                direction=direction,
                edge_types=edge_types,
                include_external=include_external,
                include_unresolved=include_unresolved,
                limit=batch_cap,
                cursor=cursor,
                deadline=deadline,
            )
            rows_fetched += fetched_cnt
            if not cand_edges:
                break

            last_e = cand_edges[-1]
            cursor = (last_e.confidence, last_e.edge_type, last_e.edge_uid)

            next_ids = {
                (e.target_node_id if direction == "outgoing" else e.source_node_id)
                for e in cand_edges
            }
            missing = next_ids - set(nodes_by_id.keys())
            fetched_map, n_rows = _fetch_nodes_by_ids(
                session, snapshot_id=snapshot_id, node_ids=missing, deadline=deadline
            )
            rows_fetched += n_rows
            nodes_by_id.update(fetched_map)

            for e in cand_edges:
                if len(edges_by_id) >= max_edges:
                    truncated = True
                    truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                    break
                nbr_id = e.target_node_id if direction == "outgoing" else e.source_node_id
                if nbr_id not in visited_depth:
                    if len(visited_depth) >= max_nodes:
                        truncated = True
                        truncation_reason = f"Node limit ({max_nodes}) reached at hop {hop}."
                        break
                    visited_depth[nbr_id] = hop
                    next_frontier.append(nbr_id)
                edges_by_id[e.id] = e

            if truncated or not has_more:
                if has_more and not truncated:
                    truncated = True
                    truncation_reason = f"Edge limit ({max_edges}) reached at hop {hop}."
                break

        if truncated:
            break
        frontier = next_frontier

    discovered = [
        _to_node_view(nodes_by_id[nid], in_cycle=(nodes_by_id[nid].scc_id is not None), depth=d)
        for nid, d in visited_depth.items()
        if nid != root.id and nid in nodes_by_id
    ]
    discovered.sort(key=lambda item: (item.depth, -item.in_degree, item.label))
    total = len(discovered)
    paged_items = discovered[offset : offset + limit]
    paged_ids = {n.id for n in paged_items} | {root.id}
    relevant_edges = _hydrate_edge_views(
        [
            e
            for e in sorted(edges_by_id.values(), key=lambda x: (x.edge_type, x.edge_uid))
            if e.source_node_id in paged_ids and e.target_node_id in paged_ids
        ],
        nodes_by_id=nodes_by_id,
        scc_by_node={nid: n.scc_id for nid, n in nodes_by_id.items() if n.scc_id is not None},
    )

    return DependencyListResult(
        snapshot_id=snapshot_id,
        root_node=_to_node_view(root, in_cycle=(root.scc_id is not None), depth=0),
        direction=direction,
        depth=depth,
        total=total,
        truncated=truncated,
        items=paged_items,
        edges=relevant_edges,
        truncation_reason=truncation_reason,
        db_rows_fetched=rows_fetched,
    )


def find_shortest_dependency_path(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    source_node_id: uuid.UUID,
    target_node_id: uuid.UUID,
    max_depth: int = 4,
    edge_types: list[str] | None = None,
    max_nodes: int = 500,
    max_edges: int = 1500,
    timeout_ms: int = 3000,
) -> ShortestPathResult:
    """Find a shortest directed dependency path with explicit node/edge/depth/time budgets."""
    _apply_statement_timeout(session, timeout_ms)
    deadline = _deadline_from_ms(timeout_ms)
    src_node = resolve_graph_node(session, snapshot_id=snapshot_id, node_id=source_node_id)
    tgt_node = resolve_graph_node(session, snapshot_id=snapshot_id, node_id=target_node_id)
    rows_fetched = 2

    if src_node.id == tgt_node.id:
        sv = _to_node_view(src_node, in_cycle=(src_node.scc_id is not None), depth=0)
        return ShortestPathResult(
            snapshot_id=snapshot_id,
            source_node=sv,
            target_node=sv,
            found=True,
            distance=0,
            nodes=[sv],
            edges=[],
            status="found",
            truncated=False,
            termination_reason=None,
            nodes_visited=1,
            edges_scanned=0,
            db_rows_fetched=rows_fetched,
        )

    parent_edge: dict[uuid.UUID, GraphEdge] = {}
    depth_map: dict[uuid.UUID, int] = {src_node.id: 0}
    queue: deque[uuid.UUID] = deque([src_node.id])
    found = False
    limit_reason: str | None = None
    edges_scanned = 0

    for hop in range(1, max_depth + 1):
        if _deadline_exceeded(deadline):
            limit_reason = "timeout_exceeded"
            break
        frontier = list(queue)
        queue.clear()
        if not frontier:
            break

        cursor: EdgeCursor | None = None
        while True:
            if _deadline_exceeded(deadline):
                limit_reason = "timeout_exceeded"
                break
            rem_edges = max_edges - edges_scanned
            if rem_edges <= 0:
                limit_reason = "edge_budget_exceeded"
                break
            if len(depth_map) >= max_nodes:
                limit_reason = "node_budget_exceeded"
                break

            batch_cap = min(rem_edges, _DEFAULT_EDGE_BATCH_SIZE)
            edges, has_more, fetched_cnt = _fetch_adjacent_edges(
                session,
                snapshot_id=snapshot_id,
                frontier_ids=frontier,
                direction="outgoing",
                edge_types=edge_types,
                include_external=True,
                include_unresolved=True,
                limit=batch_cap,
                cursor=cursor,
                deadline=deadline,
            )
            rows_fetched += fetched_cnt
            if not edges:
                if _deadline_exceeded(deadline):
                    limit_reason = "timeout_exceeded"
                break

            last_e = edges[-1]
            cursor = (last_e.confidence, last_e.edge_type, last_e.edge_uid)

            for e in edges:
                edges_scanned += 1
                nxt = e.target_node_id
                if nxt not in depth_map:
                    if len(depth_map) >= max_nodes and nxt != tgt_node.id:
                        limit_reason = "node_budget_exceeded"
                        break
                    depth_map[nxt] = hop
                    parent_edge[nxt] = e
                    if nxt == tgt_node.id:
                        found = True
                        break
                    queue.append(nxt)
                if edges_scanned >= max_edges:
                    limit_reason = "edge_budget_exceeded"
                    break

            if found:
                break
            if limit_reason is None and _deadline_exceeded(deadline):
                limit_reason = "timeout_exceeded"
                break
            if limit_reason is not None or not has_more:
                break

        if found or limit_reason is not None:
            break

    if not found and limit_reason is None and _deadline_exceeded(deadline):
        limit_reason = "timeout_exceeded"

    if not found:
        if limit_reason is not None:
            status_val: Literal["found", "not_found", "limit_reached"] = "limit_reached"
            truncated = True
            term_reason = limit_reason
        else:
            status_val = "not_found"
            truncated = False
            # max_depth_reached means no path was found within max_depth, not necessarily
            # that no path exists at greater depth in the snapshot.
            term_reason = "max_depth_reached" if queue else "no_path_exists"
        return ShortestPathResult(
            snapshot_id=snapshot_id,
            source_node=_to_node_view(src_node, in_cycle=(src_node.scc_id is not None)),
            target_node=_to_node_view(tgt_node, in_cycle=(tgt_node.scc_id is not None)),
            found=False,
            distance=None,
            nodes=[],
            edges=[],
            status=status_val,
            truncated=truncated,
            termination_reason=term_reason,
            nodes_visited=len(depth_map),
            edges_scanned=edges_scanned,
            db_rows_fetched=rows_fetched,
        )

    path_edges_orm: list[GraphEdge] = []
    path_node_ids: list[uuid.UUID] = [tgt_node.id]
    curr = tgt_node.id
    while curr != src_node.id:
        edge = parent_edge[curr]
        path_edges_orm.append(edge)
        curr = edge.source_node_id
        path_node_ids.append(curr)

    path_edges_orm.reverse()
    path_node_ids.reverse()

    nodes_by_id, n_rows = _fetch_nodes_by_ids(
        session, snapshot_id=snapshot_id, node_ids=path_node_ids, deadline=deadline
    )
    rows_fetched += n_rows
    if any(nid not in nodes_by_id for nid in path_node_ids):
        return ShortestPathResult(
            snapshot_id=snapshot_id,
            source_node=_to_node_view(src_node, in_cycle=(src_node.scc_id is not None)),
            target_node=_to_node_view(tgt_node, in_cycle=(tgt_node.scc_id is not None)),
            found=False,
            distance=None,
            nodes=[],
            edges=[],
            status="limit_reached",
            truncated=True,
            termination_reason=(
                "timeout_exceeded"
                if _deadline_exceeded(deadline)
                else "path_node_hydration_incomplete"
            ),
            nodes_visited=len(depth_map),
            edges_scanned=edges_scanned,
            db_rows_fetched=rows_fetched,
        )
    path_nodes = [
        _to_node_view(
            nodes_by_id[nid],
            in_cycle=(nodes_by_id[nid].scc_id is not None),
            depth=idx,
        )
        for idx, nid in enumerate(path_node_ids)
    ]
    path_edges = _hydrate_edge_views(
        path_edges_orm,
        nodes_by_id=nodes_by_id,
        scc_by_node={nid: n.scc_id for nid, n in nodes_by_id.items() if n.scc_id is not None},
    )

    return ShortestPathResult(
        snapshot_id=snapshot_id,
        source_node=path_nodes[0],
        target_node=path_nodes[-1],
        found=True,
        distance=len(path_edges),
        nodes=path_nodes,
        edges=path_edges,
        status="found",
        truncated=False,
        termination_reason=None,
        nodes_visited=len(depth_map),
        edges_scanned=edges_scanned,
        db_rows_fetched=rows_fetched,
    )


def analyze_impact(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_id: uuid.UUID | None = None,
    file_path: str | None = None,
    symbol_id: uuid.UUID | None = None,
    max_depth: int = 3,
    edge_types: list[str] | None = None,
    max_nodes: int = 250,
    max_edges: int = 600,
    timeout_ms: int = 3000,
) -> ImpactAnalysisResult:
    """Compute bounded static blast radius of changes to a file or symbol node."""
    _apply_statement_timeout(session, timeout_ms)
    dep_res = get_node_dependencies_or_dependents(
        session,
        snapshot_id=snapshot_id,
        node_id=node_id,
        file_path=file_path,
        symbol_id=symbol_id,
        direction="incoming",
        depth=max_depth,
        edge_types=edge_types,
        include_external=False,
        include_unresolved=False,
        limit=max_nodes,
        offset=0,
        max_nodes=max_nodes,
        max_edges=max_edges,
        timeout_ms=timeout_ms,
    )

    direct = [n for n in dep_res.items if n.depth == 1]
    transitive = [n for n in dep_res.items if n.depth >= 2]
    affected_files = {
        n.file_path
        for n in dep_res.items
        if n.file_path and not n.is_external and not n.is_unresolved
    }
    if dep_res.root_node.file_path:
        affected_files.discard(dep_res.root_node.file_path)

    total_internal_files = int(
        session.scalar(
            select(func.count(GraphNode.id)).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.node_type == "file",
                GraphNode.is_external.is_(False),
                GraphNode.is_unresolved.is_(False),
            )
        )
        or 0
    )
    denom = max(1, total_internal_files - (1 if dep_res.root_node.node_type == "file" else 0))
    blast_ratio = (
        round(min(1.0, len(affected_files) / denom), 4) if total_internal_files > 0 else 0.0
    )

    return ImpactAnalysisResult(
        snapshot_id=snapshot_id,
        target_node=dep_res.root_node,
        max_depth=max_depth,
        direct_dependents_count=len(direct),
        transitive_dependents_count=len(transitive),
        affected_file_count=len(affected_files),
        total_internal_files=total_internal_files,
        blast_radius_ratio=blast_ratio,
        truncated=dep_res.truncated,
        direct_dependents=direct,
        transitive_dependents=transitive,
        edges=dep_res.edges,
        truncation_reason=dep_res.truncation_reason,
        db_rows_fetched=dep_res.db_rows_fetched + 1,
    )
