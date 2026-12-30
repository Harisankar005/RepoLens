import { getApiBaseUrl } from "./system";

export type GraphEdgeType = "imports" | "calls" | "inherits" | "implements";
export type GraphTargetKind = "internal" | "external" | "unresolved";
export type GraphNodeType = "file" | "symbol" | "external_module" | "unresolved";
export type GraphDirection = "both" | "outgoing" | "incoming";

export interface GraphNodeItem {
  id: string;
  node_key: string;
  node_type: GraphNodeType | string;
  label: string;
  qualified_name: string | null;
  language: string | null;
  file_id: string | null;
  symbol_id: string | null;
  file_path: string | null;
  start_line: number | null;
  end_line: number | null;
  is_external: boolean;
  is_unresolved: boolean;
  in_degree: number;
  out_degree: number;
  in_cycle: boolean;
  snapshot_in_cycle?: boolean;
  scc_id?: string | null;
  depth: number;
  github_url: string | null;
  metadata_json: Record<string, unknown>;
}

export interface GraphEdgeItem {
  id: string;
  edge_uid: string;
  source_node_id: string;
  target_node_id: string;
  source_label: string;
  target_label: string;
  source_file_path: string | null;
  target_file_path: string | null;
  source_symbol_id: string | null;
  target_symbol_id: string | null;
  edge_type: GraphEdgeType | string;
  target_kind: GraphTargetKind | string;
  resolution_status: string;
  confidence: number;
  target_identifier: string;
  source_start_line: number | null;
  source_end_line: number | null;
  evidence_excerpt: string | null;
  in_cycle: boolean;
  source_github_url: string | null;
  metadata_json: Record<string, unknown>;
}

export interface GraphSummaryResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  total_nodes: number;
  total_edges: number;
  node_counts_by_type: Record<string, number>;
  edge_counts_by_type: Record<string, number>;
  edge_counts_by_target_kind: Record<string, number>;
  resolution_counts: Record<string, number>;
  cycle_count: number | null;
  cyclic_node_count: number | null;
  file_cycle_count?: number | null;
  symbol_cycle_count?: number | null;
  cycle_summary_precomputed?: boolean;
  cycle_summary_truncated?: boolean;
  cycle_summary_truncation_reason?: string | null;
  top_depended_files: GraphNodeItem[];
  top_depended_symbols: GraphNodeItem[];
  languages: Record<string, number>;
}

export interface PaginatedGraphNodesResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  items: GraphNodeItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface GraphNeighborhoodResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  root_node: GraphNodeItem | null;
  nodes: GraphNodeItem[];
  edges: GraphEdgeItem[];
  depth: number;
  direction: GraphDirection;
  truncated: boolean;
  truncation_reason: string | null;
  cycle_analysis_scope?: "local_subgraph" | "full_snapshot";
}

export interface GraphDependenciesResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  root_node: GraphNodeItem;
  direction: "outgoing" | "incoming";
  depth: number;
  total: number;
  limit: number;
  offset: number;
  truncated: boolean;
  items: GraphNodeItem[];
  edges: GraphEdgeItem[];
}

export interface GraphImpactResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  target_node: GraphNodeItem;
  max_depth: number;
  direct_dependents_count: number;
  transitive_dependents_count: number;
  affected_file_count: number;
  total_internal_files: number;
  blast_radius_ratio: number;
  truncated: boolean;
  direct_dependents: GraphNodeItem[];
  transitive_dependents: GraphNodeItem[];
  edges: GraphEdgeItem[];
  disclaimer: string;
}

export interface GraphCycleComponentItem {
  cycle_id: string;
  node_count: number;
  edge_count: number;
  nodes_truncated?: boolean;
  edges_truncated?: boolean;
  nodes: GraphNodeItem[];
  edges: GraphEdgeItem[];
}

export interface GraphCyclesResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  total: number;
  limit: number;
  offset: number;
  cycle_analysis_scope?: "full_snapshot";
  truncated?: boolean;
  truncation_reason?: string | null;
  items: GraphCycleComponentItem[];
}

async function parseGraphApiError(res: Response): Promise<Error> {
  try {
    const body = (await res.json()) as {
      error?: { message?: string; code?: string };
      detail?: string;
    };
    if (body?.error?.message) {
      return new Error(body.error.message);
    }
    if (typeof body?.detail === "string") {
      return new Error(body.detail);
    }
  } catch {
    // Ignore non-JSON body.
  }
  return new Error(`Graph request failed with HTTP ${res.status}`);
}

export async function getGraphSummary(
  repoId: string,
  snapshotId?: string,
  signal?: AbortSignal,
): Promise<GraphSummaryResponse> {
  const params = new URLSearchParams();
  if (snapshotId) params.set("snapshot_id", snapshotId);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const res = await fetch(`${getApiBaseUrl()}/api/v1/repositories/${repoId}/graph/summary${qs}`, {
    signal,
  });
  if (!res.ok) throw await parseGraphApiError(res);
  return (await res.json()) as GraphSummaryResponse;
}

export async function searchGraphNodes(
  repoId: string,
  options: {
    q?: string;
    nodeType?: GraphNodeType;
    language?: string;
    includeExternal?: boolean;
    includeUnresolved?: boolean;
    limit?: number;
    offset?: number;
    snapshotId?: string;
  },
  signal?: AbortSignal,
): Promise<PaginatedGraphNodesResponse> {
  const params = new URLSearchParams();
  if (options.q) params.set("q", options.q);
  if (options.nodeType) params.set("node_type", options.nodeType);
  if (options.language) params.set("language", options.language);
  if (options.includeExternal !== undefined) {
    params.set("include_external", String(options.includeExternal));
  }
  if (options.includeUnresolved !== undefined) {
    params.set("include_unresolved", String(options.includeUnresolved));
  }
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.snapshotId) params.set("snapshot_id", options.snapshotId);
  const res = await fetch(
    `${getApiBaseUrl()}/api/v1/repositories/${repoId}/graph/nodes?${params.toString()}`,
    { signal },
  );
  if (!res.ok) throw await parseGraphApiError(res);
  return (await res.json()) as PaginatedGraphNodesResponse;
}

export async function getGraphNeighborhood(
  repoId: string,
  options: {
    nodeId?: string;
    filePath?: string;
    direction?: GraphDirection;
    depth?: number;
    edgeTypes?: GraphEdgeType[];
    language?: string;
    includeExternal?: boolean;
    includeUnresolved?: boolean;
    maxNodes?: number;
    maxEdges?: number;
    snapshotId?: string;
  },
  signal?: AbortSignal,
): Promise<GraphNeighborhoodResponse> {
  const params = new URLSearchParams();
  if (options.nodeId) params.set("node_id", options.nodeId);
  if (options.filePath) params.set("file_path", options.filePath);
  if (options.direction) params.set("direction", options.direction);
  if (options.depth !== undefined) params.set("depth", String(options.depth));
  if (options.edgeTypes && options.edgeTypes.length > 0) {
    for (const et of options.edgeTypes) {
      params.append("edge_type", et);
    }
  }
  if (options.language) params.set("language", options.language);
  if (options.includeExternal !== undefined) {
    params.set("include_external", String(options.includeExternal));
  }
  if (options.includeUnresolved !== undefined) {
    params.set("include_unresolved", String(options.includeUnresolved));
  }
  if (options.maxNodes !== undefined) params.set("max_nodes", String(options.maxNodes));
  if (options.maxEdges !== undefined) params.set("max_edges", String(options.maxEdges));
  if (options.snapshotId) params.set("snapshot_id", options.snapshotId);

  const res = await fetch(
    `${getApiBaseUrl()}/api/v1/repositories/${repoId}/graph/neighborhood?${params.toString()}`,
    { signal },
  );
  if (!res.ok) throw await parseGraphApiError(res);
  return (await res.json()) as GraphNeighborhoodResponse;
}

export async function getGraphImpact(
  repoId: string,
  options: {
    nodeId?: string;
    filePath?: string;
    maxDepth?: number;
    edgeTypes?: GraphEdgeType[];
    snapshotId?: string;
  },
  signal?: AbortSignal,
): Promise<GraphImpactResponse> {
  const params = new URLSearchParams();
  if (options.nodeId) params.set("node_id", options.nodeId);
  if (options.filePath) params.set("file_path", options.filePath);
  if (options.maxDepth !== undefined) params.set("max_depth", String(options.maxDepth));
  if (options.edgeTypes && options.edgeTypes.length > 0) {
    for (const et of options.edgeTypes) {
      params.append("edge_type", et);
    }
  }
  if (options.snapshotId) params.set("snapshot_id", options.snapshotId);

  const res = await fetch(
    `${getApiBaseUrl()}/api/v1/repositories/${repoId}/graph/impact?${params.toString()}`,
    { signal },
  );
  if (!res.ok) throw await parseGraphApiError(res);
  return (await res.json()) as GraphImpactResponse;
}

export async function getGraphCycles(
  repoId: string,
  options: {
    nodeType?: "file" | "symbol";
    edgeTypes?: GraphEdgeType[];
    limit?: number;
    offset?: number;
    snapshotId?: string;
  },
  signal?: AbortSignal,
): Promise<GraphCyclesResponse> {
  const params = new URLSearchParams();
  if (options.nodeType) params.set("node_type", options.nodeType);
  if (options.edgeTypes && options.edgeTypes.length > 0) {
    for (const et of options.edgeTypes) {
      params.append("edge_type", et);
    }
  }
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  if (options.snapshotId) params.set("snapshot_id", options.snapshotId);

  const res = await fetch(
    `${getApiBaseUrl()}/api/v1/repositories/${repoId}/graph/cycles?${params.toString()}`,
    { signal },
  );
  if (!res.ok) throw await parseGraphApiError(res);
  return (await res.json()) as GraphCyclesResponse;
}
