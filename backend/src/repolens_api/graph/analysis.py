"""Snapshot-scoped dependency graph analysis: BFS traversal, Tarjan cycles, paths."""

from __future__ import annotations

import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import ColumnElement, asc, desc, func, or_, select, text
from sqlalchemy.orm import Session

from repolens_api.core.exceptions import NotFoundError
from repolens_api.db.models import GraphEdge, GraphNode
from repolens_api.graph.models import GraphEdgeView, GraphNodeView

STATIC_INFERENCE_DISCLAIMER = (
    "Potential impact inferred from static AST dependencies (imports, calls, inheritance, "
    "interface implementation). Runtime dynamic dispatch, reflection, dependency injection, "
    "or conditional execution is not executed or verified."
)


@dataclass(frozen=True, slots=True)
class GraphCycleComponent:
    """Single strongly connected dependency cycle within a snapshot."""

    cycle_id: str
    node_count: int
    edge_count: int
    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]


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
    cycle_count: int
    cyclic_node_count: int
    top_depended_files: list[GraphNodeView]
    top_depended_symbols: list[GraphNodeView]
    languages: dict[str, int]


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


@dataclass(frozen=True, slots=True)
class ShortestPathResult:
    """Shortest directed dependency path between two nodes in a snapshot."""

    snapshot_id: uuid.UUID
    source_node: GraphNodeView
    target_node: GraphNodeView
    found: bool
    distance: int | None
    nodes: list[GraphNodeView]
    edges: list[GraphEdgeView]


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


def _apply_statement_timeout(session: Session, timeout_ms: int) -> None:
    if timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))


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
        depth=depth,
        metadata_json=dict(node.metadata_json),
    )


def _hydrate_edge_views(
    edges: list[GraphEdge],
    *,
    nodes_by_id: dict[uuid.UUID, GraphNode],
    cyclic_node_ids: set[uuid.UUID] | None = None,
) -> list[GraphEdgeView]:
    c_set = cyclic_node_ids or set()
    views: list[GraphEdgeView] = []
    for e in edges:
        src_n = nodes_by_id.get(e.source_node_id)
        tgt_n = nodes_by_id.get(e.target_node_id)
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
                in_cycle=(e.source_node_id in c_set and e.target_node_id in c_set),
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


def _compute_sccs(
    adj: dict[uuid.UUID, list[uuid.UUID]],
) -> list[list[uuid.UUID]]:
    """Iterative Tarjan's SCC algorithm returning cyclic components (size > 1 or self-loop)."""
    index_counter = 0
    indices: dict[uuid.UUID, int] = {}
    lowlink: dict[uuid.UUID, int] = {}
    on_stack: set[uuid.UUID] = set()
    stack: list[uuid.UUID] = []
    components: list[list[uuid.UUID]] = []

    all_nodes = sorted(adj.keys(), key=str)
    for start in all_nodes:
        if start in indices:
            continue

        # Iterative DFS call stack: (node, neighbor_iterator_index)
        call_stack: list[tuple[uuid.UUID, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, idx = call_stack[-1]
            neighbors = adj.get(v, [])
            if idx < len(neighbors):
                call_stack[-1] = (v, idx + 1)
                w = neighbors[idx]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    scc: list[uuid.UUID] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        scc.append(w)
                        if w == v:
                            break
                    if len(scc) > 1 or (len(scc) == 1 and scc[0] in adj.get(scc[0], [])):
                        components.append(sorted(scc, key=str))

    components.sort(key=lambda c: (-len(c), str(c[0])))
    return components


def _load_snapshot_internal_edges(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    edge_types: list[str] | None = None,
    node_type: str | None = None,
) -> tuple[list[GraphEdge], dict[uuid.UUID, GraphNode]]:
    stmt = select(GraphEdge).where(
        GraphEdge.snapshot_id == snapshot_id,
        GraphEdge.target_kind == "internal",
    )
    if edge_types:
        stmt = stmt.where(GraphEdge.edge_type.in_(edge_types))
    edges = list(session.scalars(stmt))
    if not edges:
        return [], {}

    node_ids = {e.source_node_id for e in edges} | {e.target_node_id for e in edges}
    nodes = list(
        session.scalars(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.id.in_(node_ids),
            )
        )
    )
    nodes_by_id = {n.id: n for n in nodes}
    if node_type:
        edges = [
            e
            for e in edges
            if nodes_by_id.get(e.source_node_id) is not None
            and nodes_by_id.get(e.target_node_id) is not None
            and nodes_by_id[e.source_node_id].node_type == node_type
            and nodes_by_id[e.target_node_id].node_type == node_type
        ]
    return edges, nodes_by_id


def detect_cycles(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    node_type: str | None = None,
    edge_types: list[str] | None = None,
    limit: int = 25,
    offset: int = 0,
    timeout_ms: int = 3000,
) -> tuple[list[GraphCycleComponent], int, set[uuid.UUID]]:
    """Detect strongly connected dependency cycles inside a snapshot."""
    _apply_statement_timeout(session, timeout_ms)
    edges, nodes_by_id = _load_snapshot_internal_edges(
        session,
        snapshot_id=snapshot_id,
        edge_types=edge_types,
        node_type=node_type,
    )
    adj: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    edges_by_pair: dict[tuple[uuid.UUID, uuid.UUID], list[GraphEdge]] = defaultdict(list)
    for e in edges:
        adj[e.source_node_id].append(e.target_node_id)
        adj.setdefault(e.target_node_id, [])
        edges_by_pair[(e.source_node_id, e.target_node_id)].append(e)
    for k in adj:
        adj[k] = sorted(set(adj[k]), key=str)

    sccs = _compute_sccs(adj)
    cyclic_node_ids = {nid for comp in sccs for nid in comp}
    total = len(sccs)
    sliced = sccs[offset : offset + limit]

    results: list[GraphCycleComponent] = []
    for idx, comp_ids in enumerate(sliced, start=offset + 1):
        comp_set = set(comp_ids)
        comp_nodes = [
            _to_node_view(nodes_by_id[nid], in_cycle=True)
            for nid in sorted(
                comp_ids,
                key=lambda i: nodes_by_id[i].node_key if i in nodes_by_id else str(i),
            )
            if nid in nodes_by_id
        ]
        comp_edges_raw: list[GraphEdge] = []
        for u in comp_ids:
            for v in adj.get(u, []):
                if v in comp_set:
                    comp_edges_raw.extend(edges_by_pair.get((u, v), []))
        comp_edges_raw.sort(key=lambda e: (e.edge_type, e.edge_uid))
        comp_edges = _hydrate_edge_views(
            comp_edges_raw, nodes_by_id=nodes_by_id, cyclic_node_ids=comp_set
        )
        results.append(
            GraphCycleComponent(
                cycle_id=f"scc-{idx}",
                node_count=len(comp_nodes),
                edge_count=len(comp_edges),
                nodes=comp_nodes,
                edges=comp_edges,
            )
        )
    return results, total, cyclic_node_ids


def get_graph_summary(
    session: Session,
    *,
    repository_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    timeout_ms: int = 3000,
) -> GraphSummaryResult:
    """Compute repository snapshot graph summary, hub rankings, and cycle count."""
    _apply_statement_timeout(session, timeout_ms)

    node_type_rows = session.execute(
        select(GraphNode.node_type, func.count(GraphNode.id))
        .where(GraphNode.snapshot_id == snapshot_id)
        .group_by(GraphNode.node_type)
    ).all()
    node_counts = {str(r[0]): int(r[1]) for r in node_type_rows}
    total_nodes = sum(node_counts.values())

    edge_type_rows = session.execute(
        select(GraphEdge.edge_type, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.edge_type)
    ).all()
    edge_counts = {str(r[0]): int(r[1]) for r in edge_type_rows}

    kind_rows = session.execute(
        select(GraphEdge.target_kind, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.target_kind)
    ).all()
    kind_counts = {str(r[0]): int(r[1]) for r in kind_rows}

    res_rows = session.execute(
        select(GraphEdge.resolution_status, func.count(GraphEdge.id))
        .where(GraphEdge.snapshot_id == snapshot_id)
        .group_by(GraphEdge.resolution_status)
    ).all()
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
    languages = {str(r[0]): int(r[1]) for r in lang_rows}

    _cycles, cycle_count, cyclic_ids = detect_cycles(
        session, snapshot_id=snapshot_id, limit=200, offset=0, timeout_ms=timeout_ms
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
        cyclic_node_count=len(cyclic_ids),
        top_depended_files=[_to_node_view(n, in_cycle=(n.id in cyclic_ids)) for n in top_files_orm],
        top_depended_symbols=[
            _to_node_view(n, in_cycle=(n.id in cyclic_ids)) for n in top_symbols_orm
        ],
        languages=languages,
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
    return [_to_node_view(n) for n in rows], total


def _fetch_adjacent_edges(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    frontier_ids: list[uuid.UUID],
    direction: Literal["both", "outgoing", "incoming"],
    edge_types: list[str] | None,
    include_external: bool,
    include_unresolved: bool,
) -> list[GraphEdge]:
    if not frontier_ids:
        return []
    dir_cond: ColumnElement[bool]
    if direction == "outgoing":
        dir_cond = GraphEdge.source_node_id.in_(frontier_ids)
    elif direction == "incoming":
        dir_cond = GraphEdge.target_node_id.in_(frontier_ids)
    else:
        dir_cond = or_(
            GraphEdge.source_node_id.in_(frontier_ids),
            GraphEdge.target_node_id.in_(frontier_ids),
        )

    stmt = select(GraphEdge).where(GraphEdge.snapshot_id == snapshot_id, dir_cond)
    if edge_types:
        stmt = stmt.where(GraphEdge.edge_type.in_(edge_types))
    if not include_external:
        stmt = stmt.where(GraphEdge.target_kind != "external")
    if not include_unresolved:
        stmt = stmt.where(GraphEdge.target_kind != "unresolved")

    return list(
        session.scalars(
            stmt.order_by(
                desc(GraphEdge.confidence),
                asc(GraphEdge.edge_type),
                asc(GraphEdge.edge_uid),
            )
        )
    )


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
    """Explore a bounded BFS neighborhood around a root node (or top snapshot hub)."""
    _apply_statement_timeout(session, timeout_ms)

    root: GraphNode | None
    if root_node_id is not None or file_path is not None or symbol_id is not None:
        root = resolve_graph_node(
            session,
            snapshot_id=snapshot_id,
            node_id=root_node_id,
            file_path=file_path,
            symbol_id=symbol_id,
        )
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
            )

    depth_by_id: dict[uuid.UUID, int] = {root.id: 0}
    nodes_by_id: dict[uuid.UUID, GraphNode] = {root.id: root}
    collected_edges: dict[uuid.UUID, GraphEdge] = {}
    frontier: list[uuid.UUID] = [root.id]
    truncated = False
    truncation_reason: str | None = None

    for hop in range(1, depth + 1):
        if not frontier or len(nodes_by_id) >= max_nodes or len(collected_edges) >= max_edges:
            if frontier:
                truncated = True
                truncation_reason = "Reached bounded node or edge limit."
            break

        cand_edges = _fetch_adjacent_edges(
            session,
            snapshot_id=snapshot_id,
            frontier_ids=frontier,
            direction=direction,
            edge_types=edge_types,
            include_external=include_external,
            include_unresolved=include_unresolved,
        )
        if not cand_edges:
            break

        new_node_ids = {
            nid
            for e in cand_edges
            for nid in (e.source_node_id, e.target_node_id)
            if nid not in nodes_by_id
        }
        if new_node_ids:
            fetched_nodes = list(
                session.scalars(
                    select(GraphNode).where(
                        GraphNode.snapshot_id == snapshot_id,
                        GraphNode.id.in_(new_node_ids),
                    )
                )
            )
            fetched_map = {n.id: n for n in fetched_nodes}
        else:
            fetched_map = {}

        next_frontier: list[uuid.UUID] = []
        for e in cand_edges:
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

            for n in (src_node, tgt_node):
                if n.id not in nodes_by_id:
                    if len(nodes_by_id) >= max_nodes:
                        truncated = True
                        truncation_reason = f"Node limit ({max_nodes}) reached at hop {hop}."
                        break
                    nodes_by_id[n.id] = n
                    depth_by_id[n.id] = hop
                    next_frontier.append(n.id)
            if e.source_node_id in nodes_by_id and e.target_node_id in nodes_by_id:
                collected_edges[e.id] = e

        if truncated:
            break
        frontier = next_frontier

    # Compute local cycle membership among fetched internal edges
    local_adj: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for e in collected_edges.values():
        if e.target_kind == "internal":
            local_adj[e.source_node_id].append(e.target_node_id)
            local_adj.setdefault(e.target_node_id, [])
    local_sccs = _compute_sccs(local_adj)
    cyclic_ids = {nid for comp in local_sccs for nid in comp}

    ordered_nodes = [
        _to_node_view(
            n,
            in_cycle=(n.id in cyclic_ids),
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
        cyclic_node_ids=cyclic_ids,
    )
    root_view = _to_node_view(root, in_cycle=(root.id in cyclic_ids), depth=0)

    return NeighborhoodResult(
        snapshot_id=snapshot_id,
        root_node=root_view,
        nodes=ordered_nodes,
        edges=ordered_edges,
        depth=depth,
        direction=direction,
        truncated=truncated,
        truncation_reason=truncation_reason,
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
    timeout_ms: int = 3000,
) -> DependencyListResult:
    """List direct and transitive dependencies or dependents with pagination."""
    _apply_statement_timeout(session, timeout_ms)
    root = resolve_graph_node(
        session,
        snapshot_id=snapshot_id,
        node_id=node_id,
        file_path=file_path,
        symbol_id=symbol_id,
    )

    visited_depth: dict[uuid.UUID, int] = {root.id: 0}
    nodes_by_id: dict[uuid.UUID, GraphNode] = {root.id: root}
    edges_by_id: dict[uuid.UUID, GraphEdge] = {}
    frontier = [root.id]
    truncated = False

    for hop in range(1, depth + 1):
        if not frontier:
            break
        cand_edges = _fetch_adjacent_edges(
            session,
            snapshot_id=snapshot_id,
            frontier_ids=frontier,
            direction=direction,
            edge_types=edge_types,
            include_external=include_external,
            include_unresolved=include_unresolved,
        )
        if not cand_edges:
            break

        next_ids = {
            (e.target_node_id if direction == "outgoing" else e.source_node_id) for e in cand_edges
        }
        missing = next_ids - set(nodes_by_id.keys())
        if missing:
            fetched = list(
                session.scalars(
                    select(GraphNode).where(
                        GraphNode.snapshot_id == snapshot_id,
                        GraphNode.id.in_(missing),
                    )
                )
            )
            for n in fetched:
                nodes_by_id[n.id] = n

        next_frontier: list[uuid.UUID] = []
        for e in cand_edges:
            edges_by_id[e.id] = e
            nbr_id = e.target_node_id if direction == "outgoing" else e.source_node_id
            if nbr_id not in visited_depth:
                if len(visited_depth) >= max_nodes:
                    truncated = True
                    continue
                visited_depth[nbr_id] = hop
                next_frontier.append(nbr_id)
        frontier = next_frontier
        if truncated:
            break

    discovered = [
        _to_node_view(nodes_by_id[nid], depth=d)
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
    )

    return DependencyListResult(
        snapshot_id=snapshot_id,
        root_node=_to_node_view(root, depth=0),
        direction=direction,
        depth=depth,
        total=total,
        truncated=truncated,
        items=paged_items,
        edges=relevant_edges,
    )


def find_shortest_dependency_path(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    source_node_id: uuid.UUID,
    target_node_id: uuid.UUID,
    max_depth: int = 4,
    edge_types: list[str] | None = None,
    timeout_ms: int = 3000,
) -> ShortestPathResult:
    """Find a shortest directed dependency path between two nodes within max_depth."""
    _apply_statement_timeout(session, timeout_ms)
    src_node = resolve_graph_node(session, snapshot_id=snapshot_id, node_id=source_node_id)
    tgt_node = resolve_graph_node(session, snapshot_id=snapshot_id, node_id=target_node_id)

    if src_node.id == tgt_node.id:
        sv = _to_node_view(src_node, depth=0)
        return ShortestPathResult(
            snapshot_id=snapshot_id,
            source_node=sv,
            target_node=sv,
            found=True,
            distance=0,
            nodes=[sv],
            edges=[],
        )

    parent_edge: dict[uuid.UUID, GraphEdge] = {}
    depth_map: dict[uuid.UUID, int] = {src_node.id: 0}
    queue: deque[uuid.UUID] = deque([src_node.id])
    found = False

    for hop in range(1, max_depth + 1):
        frontier = list(queue)
        queue.clear()
        if not frontier:
            break
        edges = _fetch_adjacent_edges(
            session,
            snapshot_id=snapshot_id,
            frontier_ids=frontier,
            direction="outgoing",
            edge_types=edge_types,
            include_external=True,
            include_unresolved=True,
        )
        for e in edges:
            nxt = e.target_node_id
            if nxt not in depth_map:
                depth_map[nxt] = hop
                parent_edge[nxt] = e
                if nxt == tgt_node.id:
                    found = True
                    break
                queue.append(nxt)
        if found:
            break

    if not found:
        return ShortestPathResult(
            snapshot_id=snapshot_id,
            source_node=_to_node_view(src_node),
            target_node=_to_node_view(tgt_node),
            found=False,
            distance=None,
            nodes=[],
            edges=[],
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

    fetched_nodes = list(
        session.scalars(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.id.in_(path_node_ids),
            )
        )
    )
    nodes_by_id = {n.id: n for n in fetched_nodes}
    path_nodes = [
        _to_node_view(nodes_by_id[nid], depth=idx)
        for idx, nid in enumerate(path_node_ids)
        if nid in nodes_by_id
    ]
    path_edges = _hydrate_edge_views(path_edges_orm, nodes_by_id=nodes_by_id)

    return ShortestPathResult(
        snapshot_id=snapshot_id,
        source_node=path_nodes[0],
        target_node=path_nodes[-1],
        found=True,
        distance=len(path_edges),
        nodes=path_nodes,
        edges=path_edges,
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
    )
