"""Phase 4 versioned dependency graph exploration, path, impact, and cycle endpoints."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from repolens_api.api.dependencies import get_database
from repolens_api.api.schemas import (
    GraphCycleComponentItem,
    GraphCyclesResponse,
    GraphDependenciesResponse,
    GraphEdgeItem,
    GraphImpactResponse,
    GraphNeighborhoodResponse,
    GraphNodeItem,
    GraphPathResponse,
    GraphSummaryResponse,
    PaginatedGraphNodesResponse,
)
from repolens_api.core.config import Settings, get_settings
from repolens_api.core.exceptions import ConflictError, NotFoundError, ValidationError
from repolens_api.db.models import Repository, Snapshot
from repolens_api.db.repository_store import get_repository
from repolens_api.db.session import Database
from repolens_api.graph.analysis import (
    analyze_impact,
    detect_cycles_bounded,
    explore_neighborhood,
    find_shortest_dependency_path,
    get_graph_summary,
    get_node_dependencies_or_dependents,
    list_graph_nodes,
)

router = APIRouter(prefix="/api/v1/repositories/{repo_id}/graph", tags=["dependency-graph"])

_VALID_EDGE_TYPES = frozenset({"imports", "calls", "inherits", "implements"})


def _parse_edge_types(raw: list[str] | None) -> list[str] | None:
    if not raw:
        return None
    parsed: list[str] = []
    for item in raw:
        for part in item.split(","):
            val = part.strip().lower()
            if not val:
                continue
            if val not in _VALID_EDGE_TYPES:
                raise ValidationError(
                    f"Unsupported edge_type '{val}'. "
                    "Allowed: imports, calls, inherits, implements.",
                    code="invalid_edge_type",
                )
            if val not in parsed:
                parsed.append(val)
    return parsed or None


def _resolve_completed_snapshot(
    session: Session,
    *,
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID | None,
) -> tuple[Repository, Snapshot]:
    repo = get_repository(session, repo_id)
    if repo is None:
        raise NotFoundError(
            f"Repository '{repo_id}' was not found.",
            code="repository_not_found",
        )
    target_id = snapshot_id or repo.latest_snapshot_id
    if target_id is None:
        raise ConflictError(
            f"Repository '{repo.owner}/{repo.name}' has no completed snapshot yet.",
            code="snapshot_not_ready",
            details={"repository_id": str(repo_id)},
        )
    snap = session.scalar(
        select(Snapshot).where(
            Snapshot.id == target_id,
            Snapshot.repository_id == repo_id,
        )
    )
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{target_id}' was not found for repository '{repo_id}'.",
            code="snapshot_not_found",
        )
    if snap.status != "completed":
        raise ConflictError(
            f"Snapshot '{snap.id}' is not completed (status='{snap.status}').",
            code="snapshot_not_ready",
            details={"snapshot_id": str(snap.id), "status": snap.status},
        )
    return repo, snap


@router.get(
    "/summary",
    response_model=GraphSummaryResponse,
    summary="Get dependency graph summary, hub rankings, and cycle counts for a snapshot",
)
async def get_repository_graph_summary(
    repo_id: uuid.UUID,
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphSummaryResponse:
    """Return snapshot-scoped dependency graph metrics and most-depended files/symbols."""

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        summary = get_graph_summary(
            session,
            repository_id=repo.id,
            snapshot_id=snap.id,
            commit_sha=snap.commit_sha,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, summary

    repo, snap, summary = await db.run_in_session(_run)
    return GraphSummaryResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        total_nodes=summary.total_nodes,
        total_edges=summary.total_edges,
        node_counts_by_type=summary.node_counts_by_type,
        edge_counts_by_type=summary.edge_counts_by_type,
        edge_counts_by_target_kind=summary.edge_counts_by_target_kind,
        resolution_counts=summary.resolution_counts,
        cycle_count=summary.cycle_count,
        cyclic_node_count=summary.cyclic_node_count,
        file_cycle_count=summary.file_cycle_count,
        symbol_cycle_count=summary.symbol_cycle_count,
        cycle_summary_precomputed=summary.cycle_summary_precomputed,
        cycle_summary_truncated=summary.cycle_summary_truncated,
        cycle_summary_truncation_reason=summary.cycle_summary_truncation_reason,
        top_depended_files=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in summary.top_depended_files
        ],
        top_depended_symbols=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in summary.top_depended_symbols
        ],
        languages=summary.languages,
    )


@router.get(
    "/nodes",
    response_model=PaginatedGraphNodesResponse,
    summary="Search and paginate dependency graph nodes in a snapshot",
)
async def get_repository_graph_nodes(
    repo_id: uuid.UUID,
    q: str | None = Query(default=None, max_length=200),
    node_type: Literal["file", "symbol", "external_module", "unresolved"] | None = Query(
        default=None
    ),
    language: str | None = Query(default=None, max_length=64),
    include_external: bool = Query(default=True),
    include_unresolved: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> PaginatedGraphNodesResponse:
    """Search files, symbols, external modules, and unresolved nodes within a snapshot."""

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        items, total = list_graph_nodes(
            session,
            snapshot_id=snap.id,
            q=q,
            node_type=node_type,
            language=language,
            include_external=include_external,
            include_unresolved=include_unresolved,
            limit=limit,
            offset=offset,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, items, total

    repo, snap, items, total = await db.run_in_session(_run)
    return PaginatedGraphNodesResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        items=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in items
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/neighborhood",
    response_model=GraphNeighborhoodResponse,
    summary="Explore a bounded dependency graph neighborhood around a node or top hub",
)
async def get_repository_graph_neighborhood(
    repo_id: uuid.UUID,
    node_id: uuid.UUID | None = Query(default=None),
    file_path: str | None = Query(default=None, max_length=1024),
    symbol_id: uuid.UUID | None = Query(default=None),
    direction: Literal["both", "outgoing", "incoming"] = Query(default="both"),
    depth: int = Query(default=2, ge=1, le=5),
    edge_type: list[str] | None = Query(default=None),
    language: str | None = Query(default=None, max_length=64),
    include_external: bool = Query(default=True),
    include_unresolved: bool = Query(default=True),
    max_nodes: int | None = Query(default=None, ge=5, le=500),
    max_edges: int | None = Query(default=None, ge=5, le=1500),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphNeighborhoodResponse:
    """Fetch a bounded BFS subgraph without loading an entire large repository at once."""
    edge_types = _parse_edge_types(edge_type)
    bounded_depth = min(depth, settings.graph_max_depth)
    bounded_nodes = min(max_nodes or 80, settings.graph_max_nodes)
    bounded_edges = min(max_edges or 240, settings.graph_max_edges)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = explore_neighborhood(
            session,
            snapshot_id=snap.id,
            root_node_id=node_id,
            file_path=file_path,
            symbol_id=symbol_id,
            direction=direction,
            depth=bounded_depth,
            edge_types=edge_types,
            language=language,
            include_external=include_external,
            include_unresolved=include_unresolved,
            max_nodes=bounded_nodes,
            max_edges=bounded_edges,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphNeighborhoodResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        root_node=(
            GraphNodeItem.from_view(
                res.root_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
            )
            if res.root_node
            else None
        ),
        nodes=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.nodes
        ],
        edges=[
            GraphEdgeItem.from_view(e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for e in res.edges
        ],
        depth=res.depth,
        direction=res.direction,
        truncated=res.truncated,
        truncation_reason=res.truncation_reason,
        cycle_analysis_scope=res.cycle_analysis_scope,
    )


def _validate_target_selector(
    node_id: uuid.UUID | None,
    file_path: str | None,
    symbol_id: uuid.UUID | None,
) -> None:
    if node_id is None and not file_path and symbol_id is None:
        raise ValidationError(
            "Provide one of node_id, file_path, or symbol_id.",
            code="missing_graph_node_selector",
        )


@router.get(
    "/dependencies",
    response_model=GraphDependenciesResponse,
    summary="List direct and transitive outgoing dependencies for a file or symbol",
)
async def get_repository_node_dependencies(
    repo_id: uuid.UUID,
    node_id: uuid.UUID | None = Query(default=None),
    file_path: str | None = Query(default=None, max_length=1024),
    symbol_id: uuid.UUID | None = Query(default=None),
    depth: int = Query(default=1, ge=1, le=5),
    edge_type: list[str] | None = Query(default=None),
    include_external: bool = Query(default=True),
    include_unresolved: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphDependenciesResponse:
    """Return outgoing dependencies for the selected file or symbol."""
    _validate_target_selector(node_id, file_path, symbol_id)
    edge_types = _parse_edge_types(edge_type)
    bounded_depth = min(depth, settings.graph_max_depth)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = get_node_dependencies_or_dependents(
            session,
            snapshot_id=snap.id,
            node_id=node_id,
            file_path=file_path,
            symbol_id=symbol_id,
            direction="outgoing",
            depth=bounded_depth,
            edge_types=edge_types,
            include_external=include_external,
            include_unresolved=include_unresolved,
            limit=limit,
            offset=offset,
            max_nodes=settings.graph_max_nodes,
            max_edges=settings.graph_max_edges,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphDependenciesResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        root_node=GraphNodeItem.from_view(
            res.root_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
        ),
        direction=res.direction,
        depth=res.depth,
        total=res.total,
        limit=limit,
        offset=offset,
        truncated=res.truncated,
        truncation_reason=res.truncation_reason,
        items=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.items
        ],
        edges=[
            GraphEdgeItem.from_view(e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for e in res.edges
        ],
    )


@router.get(
    "/dependents",
    response_model=GraphDependenciesResponse,
    summary="Reverse dependency lookup for callers and importers of a file or symbol",
)
async def get_repository_node_dependents(
    repo_id: uuid.UUID,
    node_id: uuid.UUID | None = Query(default=None),
    file_path: str | None = Query(default=None, max_length=1024),
    symbol_id: uuid.UUID | None = Query(default=None),
    depth: int = Query(default=1, ge=1, le=5),
    edge_type: list[str] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphDependenciesResponse:
    """Return reverse incoming dependents for the selected file or symbol."""
    _validate_target_selector(node_id, file_path, symbol_id)
    edge_types = _parse_edge_types(edge_type)
    bounded_depth = min(depth, settings.graph_max_depth)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = get_node_dependencies_or_dependents(
            session,
            snapshot_id=snap.id,
            node_id=node_id,
            file_path=file_path,
            symbol_id=symbol_id,
            direction="incoming",
            depth=bounded_depth,
            edge_types=edge_types,
            include_external=False,
            include_unresolved=False,
            limit=limit,
            offset=offset,
            max_nodes=settings.graph_max_nodes,
            max_edges=settings.graph_max_edges,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphDependenciesResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        root_node=GraphNodeItem.from_view(
            res.root_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
        ),
        direction=res.direction,
        depth=res.depth,
        total=res.total,
        limit=limit,
        offset=offset,
        truncated=res.truncated,
        truncation_reason=res.truncation_reason,
        items=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.items
        ],
        edges=[
            GraphEdgeItem.from_view(e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for e in res.edges
        ],
    )


@router.get(
    "/paths",
    response_model=GraphPathResponse,
    summary="Discover shortest directed dependency path between two graph nodes",
)
async def get_repository_dependency_path(
    repo_id: uuid.UUID,
    source_node_id: uuid.UUID = Query(...),
    target_node_id: uuid.UUID = Query(...),
    max_depth: int = Query(default=4, ge=1, le=6),
    edge_type: list[str] | None = Query(default=None),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphPathResponse:
    """Compute a bounded BFS shortest path between two snapshot nodes.

    ``status='not_found'`` with ``termination_reason='max_depth_reached'`` indicates no
    path was found within the requested ``max_depth`` bound, not necessarily that no path exists.
    """
    edge_types = _parse_edge_types(edge_type)
    bounded_depth = min(max_depth, settings.graph_max_depth)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = find_shortest_dependency_path(
            session,
            snapshot_id=snap.id,
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            max_depth=bounded_depth,
            edge_types=edge_types,
            max_nodes=settings.graph_path_max_nodes,
            max_edges=settings.graph_path_max_edges,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphPathResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        source_node=GraphNodeItem.from_view(
            res.source_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
        ),
        target_node=GraphNodeItem.from_view(
            res.target_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
        ),
        found=res.found,
        status=res.status,
        truncated=res.truncated,
        termination_reason=res.termination_reason,
        nodes_visited=res.nodes_visited,
        edges_scanned=res.edges_scanned,
        distance=res.distance,
        nodes=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.nodes
        ],
        edges=[
            GraphEdgeItem.from_view(e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for e in res.edges
        ],
    )


@router.get(
    "/impact",
    response_model=GraphImpactResponse,
    summary="Analyze static change-impact blast radius for a selected file or symbol",
)
async def get_repository_change_impact(
    repo_id: uuid.UUID,
    node_id: uuid.UUID | None = Query(default=None),
    file_path: str | None = Query(default=None, max_length=1024),
    symbol_id: uuid.UUID | None = Query(default=None),
    max_depth: int = Query(default=3, ge=1, le=5),
    edge_type: list[str] | None = Query(default=None),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphImpactResponse:
    """Compute direct and transitive reverse dependents inferred from static AST edges."""
    _validate_target_selector(node_id, file_path, symbol_id)
    edge_types = _parse_edge_types(edge_type)
    bounded_depth = min(max_depth, settings.graph_max_depth)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = analyze_impact(
            session,
            snapshot_id=snap.id,
            node_id=node_id,
            file_path=file_path,
            symbol_id=symbol_id,
            max_depth=bounded_depth,
            edge_types=edge_types,
            max_nodes=settings.graph_max_nodes,
            max_edges=settings.graph_max_edges,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphImpactResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        target_node=GraphNodeItem.from_view(
            res.target_node, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
        ),
        max_depth=res.max_depth,
        direct_dependents_count=res.direct_dependents_count,
        transitive_dependents_count=res.transitive_dependents_count,
        affected_file_count=res.affected_file_count,
        total_internal_files=res.total_internal_files,
        blast_radius_ratio=res.blast_radius_ratio,
        truncated=res.truncated,
        truncation_reason=res.truncation_reason,
        direct_dependents=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.direct_dependents
        ],
        transitive_dependents=[
            GraphNodeItem.from_view(n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for n in res.transitive_dependents
        ],
        edges=[
            GraphEdgeItem.from_view(e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha)
            for e in res.edges
        ],
        disclaimer=res.disclaimer,
    )


@router.get(
    "/cycles",
    response_model=GraphCyclesResponse,
    summary="Report strongly connected cyclic dependencies in a snapshot",
)
async def get_repository_dependency_cycles(
    repo_id: uuid.UUID,
    node_type: Literal["file", "symbol"] | None = Query(default=None),
    edge_type: list[str] | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    snapshot_id: uuid.UUID | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_database),
) -> GraphCyclesResponse:
    """Detect strongly connected dependency cycles using Tarjan's algorithm."""
    edge_types = _parse_edge_types(edge_type)

    def _run(session: Session):  # type: ignore[no-untyped-def]
        repo, snap = _resolve_completed_snapshot(session, repo_id=repo_id, snapshot_id=snapshot_id)
        res = detect_cycles_bounded(
            session,
            snapshot_id=snap.id,
            node_type=node_type,
            edge_types=edge_types,
            limit=limit,
            offset=offset,
            max_scan_edges=settings.graph_cycle_max_scan_edges,
            max_nodes_per_component=settings.graph_cycle_max_nodes_per_component,
            max_edges_per_component=settings.graph_cycle_max_edges_per_component,
            timeout_ms=settings.graph_query_timeout_ms,
        )
        return repo, snap, res

    repo, snap, res = await db.run_in_session(_run)
    return GraphCyclesResponse(
        repository_id=repo.id,
        snapshot_id=snap.id,
        commit_sha=snap.commit_sha,
        total=res.total,
        limit=limit,
        offset=offset,
        cycle_analysis_scope=res.cycle_analysis_scope,
        truncated=res.truncated,
        truncation_reason=res.truncation_reason,
        items=[
            GraphCycleComponentItem(
                cycle_id=c.cycle_id,
                node_count=c.node_count,
                edge_count=c.edge_count,
                nodes_truncated=c.nodes_truncated,
                edges_truncated=c.edges_truncated,
                nodes=[
                    GraphNodeItem.from_view(
                        n, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
                    )
                    for n in c.nodes
                ],
                edges=[
                    GraphEdgeItem.from_view(
                        e, owner=repo.owner, name=repo.name, commit_sha=snap.commit_sha
                    )
                    for e in c.edges
                ],
            )
            for c in res.components
        ],
    )
