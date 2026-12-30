"""Bounded, snapshot-scoped dependency graph context builder for RAG Q&A."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import asc, case, desc, or_, select, text
from sqlalchemy.orm import Session

from repolens_api.db.models import GraphEdge, GraphNode
from repolens_api.retrieval.fusion import GroundedContext


@dataclass(frozen=True, slots=True)
class GraphRagEdgeSummary:
    """Compact statically inferred dependency edge surfaced alongside RAG chunks."""

    source_label: str
    target_label: str
    edge_type: str
    target_kind: str
    resolution_status: str
    confidence: float
    source_file_path: str | None
    source_start_line: int | None
    target_file_path: str | None


@dataclass(frozen=True, slots=True)
class GraphRagContext:
    """Bounded static dependency relationships attached to a single RAG prompt."""

    snapshot_id: uuid.UUID
    edges: tuple[GraphRagEdgeSummary, ...]
    prompt_block: str | None


def _sanitize_graph_text(value: str, max_len: int = 240) -> str:
    """Strip newlines and control chars so graph metadata cannot forge prompt sections."""
    cleaned = " ".join(value.replace("\r", " ").replace("\n", " ").split())
    return cleaned[:max_len]


def fetch_bounded_graph_context(
    session: Session,
    *,
    snapshot_id: uuid.UUID,
    context: GroundedContext,
    max_edges: int = 12,
    timeout_ms: int = 1000,
) -> GraphRagContext:
    """Fetch bounded 1-hop incoming/outgoing static dependencies for retrieved evidence chunks."""
    if max_edges <= 0 or not context.items:
        return GraphRagContext(snapshot_id=snapshot_id, edges=(), prompt_block=None)

    if timeout_ms > 0:
        session.execute(text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))

    file_ids = {item.chunk.file_id for item in context.items}
    qnames = {item.chunk.qualified_name for item in context.items if item.chunk.qualified_name}

    node_filters = [GraphNode.file_id.in_(file_ids)]
    if qnames:
        node_filters.append(GraphNode.qualified_name.in_(qnames))

    matched_nodes = list(
        session.scalars(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.is_external.is_(False),
                GraphNode.is_unresolved.is_(False),
                or_(*node_filters),
            )
        )
    )
    if not matched_nodes:
        return GraphRagContext(snapshot_id=snapshot_id, edges=(), prompt_block=None)

    node_ids = [n.id for n in matched_nodes]
    edges = list(
        session.scalars(
            select(GraphEdge)
            .where(
                GraphEdge.snapshot_id == snapshot_id,
                or_(
                    GraphEdge.source_node_id.in_(node_ids),
                    GraphEdge.target_node_id.in_(node_ids),
                ),
            )
            .order_by(
                desc(case((GraphEdge.target_kind == "internal", 1), else_=0)),
                desc(GraphEdge.confidence),
                asc(GraphEdge.edge_type),
                asc(GraphEdge.edge_uid),
            )
            .limit(max_edges)
        )
    )
    if not edges:
        return GraphRagContext(snapshot_id=snapshot_id, edges=(), prompt_block=None)

    all_node_ids = {e.source_node_id for e in edges} | {e.target_node_id for e in edges}
    hydrated_nodes = {
        n.id: n
        for n in session.scalars(
            select(GraphNode).where(
                GraphNode.snapshot_id == snapshot_id,
                GraphNode.id.in_(all_node_ids),
            )
        )
    }

    summaries: list[GraphRagEdgeSummary] = []
    lines: list[str] = []
    for edge in edges:
        src = hydrated_nodes.get(edge.source_node_id)
        tgt = hydrated_nodes.get(edge.target_node_id)
        src_label = _sanitize_graph_text(src.label if src else str(edge.source_node_id))
        tgt_label = _sanitize_graph_text(tgt.label if tgt else edge.target_identifier)
        src_file = _sanitize_graph_text(src.file_path, 512) if src and src.file_path else None
        tgt_file = _sanitize_graph_text(tgt.file_path, 512) if tgt and tgt.file_path else None
        summaries.append(
            GraphRagEdgeSummary(
                source_label=src_label,
                target_label=tgt_label,
                edge_type=edge.edge_type,
                target_kind=edge.target_kind,
                resolution_status=edge.resolution_status,
                confidence=edge.confidence,
                source_file_path=src_file,
                source_start_line=edge.source_start_line,
                target_file_path=tgt_file,
            )
        )
        loc = (
            f" ({src_file}:L{edge.source_start_line})"
            if src_file and edge.source_start_line
            else ""
        )
        tgt_loc = f" -> file:{tgt_file}" if tgt_file else ""
        lines.append(
            f"- [STATIC_INFERRED {edge.edge_type} | {edge.resolution_status} | "
            f"conf={edge.confidence:.2f}] {src_label}{loc} -> {tgt_label}{tgt_loc}"
        )

    return GraphRagContext(
        snapshot_id=snapshot_id,
        edges=tuple(summaries),
        prompt_block="\n".join(lines),
    )
