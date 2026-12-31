import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowDownLeft,
  ArrowUpRight,
  Compass,
  ExternalLink,
  GitFork,
  Info,
  Loader2,
  Maximize2,
  RefreshCw,
  Search,
  ZoomIn,
  ZoomOut,
} from "lucide-react";

import {
  getGraphCycles,
  getGraphImpact,
  getGraphNeighborhood,
  getGraphSummary,
  type GraphCycleComponentItem,
  type GraphDirection,
  type GraphEdgeItem,
  type GraphEdgeType,
  type GraphImpactResponse,
  type GraphNodeItem,
  type GraphSummaryResponse,
  searchGraphNodes,
} from "../api/graph";
import type { LanguageStat } from "../api/repositories";
import {
  computeDeterministicGraphLayout,
  graphCanvasSize,
} from "./graphLayout";

interface DependencyGraphPanelProps {
  repoId: string;
  snapshotId: string | null;
  languages: LanguageStat[];
  refreshToken: number;
}

type GraphViewMode = "neighborhood" | "outgoing" | "incoming" | "impact" | "cycles";

const ALL_EDGE_TYPES: GraphEdgeType[] = ["imports", "calls", "inherits", "implements"];

function nodeAccentClasses(node: GraphNodeItem, isSelected: boolean, isRoot: boolean): {
  fill: string;
  stroke: string;
  badgeText: string;
} {
  if (node.in_cycle) {
    return {
      fill: isSelected ? "fill-rose-600/20" : "fill-rose-500/12",
      stroke: isSelected || isRoot ? "stroke-rose-600 dark:stroke-rose-400" : "stroke-rose-500/80",
      badgeText: "Cycle",
    };
  }
  if (node.is_unresolved) {
    return {
      fill: isSelected ? "fill-amber-500/25" : "fill-amber-500/12",
      stroke: "stroke-amber-600 dark:stroke-amber-400",
      badgeText: "Unresolved",
    };
  }
  if (node.is_external) {
    return {
      fill: isSelected ? "fill-indigo-500/20" : "fill-slate-500/10",
      stroke: "stroke-indigo-500 dark:stroke-indigo-400",
      badgeText: "External",
    };
  }
  if (node.node_type === "symbol") {
    return {
      fill: isSelected ? "fill-emerald-500/25" : "fill-emerald-500/12",
      stroke:
        isSelected || isRoot
          ? "stroke-emerald-600 dark:stroke-emerald-400"
          : "stroke-emerald-600/75 dark:stroke-emerald-400/75",
      badgeText: "Symbol",
    };
  }
  return {
    fill: isSelected || isRoot ? "fill-sky-500/25" : "fill-sky-500/12",
    stroke:
      isSelected || isRoot
        ? "stroke-sky-700 dark:stroke-sky-300"
        : "stroke-sky-600/80 dark:stroke-sky-400/80",
    badgeText: "File",
  };
}

function edgeStrokeClass(edge: GraphEdgeItem): string {
  if (edge.in_cycle) return "stroke-rose-600 dark:stroke-rose-400";
  if (edge.target_kind === "unresolved") return "stroke-amber-600 dark:stroke-amber-400";
  if (edge.target_kind === "external") return "stroke-indigo-500/70 dark:stroke-indigo-400/70";
  if (edge.edge_type === "inherits" || edge.edge_type === "implements") {
    return "stroke-violet-600 dark:stroke-violet-400";
  }
  if (edge.edge_type === "calls") return "stroke-emerald-600 dark:stroke-emerald-400";
  return "stroke-sky-600/80 dark:stroke-sky-400/80";
}

export function DependencyGraphPanel({
  repoId,
  snapshotId,
  languages,
  refreshToken,
}: DependencyGraphPanelProps) {
  const searchInputId = useId();
  const langSelectId = useId();
  const depthSelectId = useId();
  const maxNodesSelectId = useId();

  const [summary, setSummary] = useState<GraphSummaryResponse | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(false);
  const [summaryError, setSummaryError] = useState<string | null>(null);

  const [viewMode, setViewMode] = useState<GraphViewMode>("neighborhood");
  const [focusNodeId, setFocusNodeId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);

  const [depth, setDepth] = useState<number>(2);
  const [maxNodes, setMaxNodes] = useState<number>(60);
  const [languageFilter, setLanguageFilter] = useState<string>("");
  const [enabledEdgeTypes, setEnabledEdgeTypes] = useState<GraphEdgeType[]>([...ALL_EDGE_TYPES]);
  const [includeExternal, setIncludeExternal] = useState<boolean>(true);
  const [includeUnresolved, setIncludeUnresolved] = useState<boolean>(true);

  const [searchQuery, setSearchQuery] = useState<string>("");
  const [searchResults, setSearchResults] = useState<GraphNodeItem[]>([]);
  const [searchingNodes, setSearchingNodes] = useState<boolean>(false);

  const [graphNodes, setGraphNodes] = useState<GraphNodeItem[]>([]);
  const [graphEdges, setGraphEdges] = useState<GraphEdgeItem[]>([]);
  const [rootNode, setRootNode] = useState<GraphNodeItem | null>(null);
  const [truncated, setTruncated] = useState<boolean>(false);
  const [truncationReason, setTruncationReason] = useState<string | null>(null);

  const [impactData, setImpactData] = useState<GraphImpactResponse | null>(null);
  const [cyclesData, setCyclesData] = useState<GraphCycleComponentItem[]>([]);
  const [cyclesTotal, setCyclesTotal] = useState<number>(0);
  const [cycleScope, setCycleScope] = useState<"local_subgraph" | "full_snapshot">(
    "local_subgraph",
  );

  const [graphLoading, setGraphLoading] = useState<boolean>(false);
  const [graphError, setGraphError] = useState<string | null>(null);

  // Interactive zoom & pan transform state
  const [zoom, setZoom] = useState<number>(1);
  const [pan, setPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const dragStateRef = useRef<{
    active: boolean;
    startX: number;
    startY: number;
    origPanX: number;
    origPanY: number;
  }>({ active: false, startX: 0, startY: 0, origPanX: 0, origPanY: 0 });

  useEffect(() => {
    setFocusNodeId(null);
    setSelectedNodeId(null);
    setSearchQuery("");
    setSearchResults([]);
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, [repoId, snapshotId]);

  const loadSummary = useCallback(
    async (signal?: AbortSignal) => {
      if (!snapshotId) return;
      setSummaryLoading(true);
      setSummaryError(null);
      try {
        const res = await getGraphSummary(repoId, snapshotId, signal);
        setSummary(res);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setSummaryError(err instanceof Error ? err.message : "Failed to load graph summary.");
      } finally {
        if (!signal?.aborted) setSummaryLoading(false);
      }
    },
    [repoId, snapshotId],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadSummary(controller.signal);
    return () => controller.abort();
  }, [loadSummary, refreshToken]);

  const loadGraphView = useCallback(
    async (signal?: AbortSignal) => {
      if (!snapshotId) return;
      setGraphLoading(true);
      setGraphError(null);

      try {
        if (viewMode === "cycles") {
          const cyc = await getGraphCycles(
            repoId,
            {
              edgeTypes: enabledEdgeTypes.length < 4 ? enabledEdgeTypes : undefined,
              limit: 25,
              offset: 0,
              snapshotId,
            },
            signal,
          );
          setCyclesData(cyc.items);
          setCyclesTotal(cyc.total);
          setCycleScope("full_snapshot");
          if (cyc.items.length > 0) {
            const first = cyc.items[0];
            setRootNode(first.nodes[0] ?? null);
            setGraphNodes(first.nodes);
            setGraphEdges(first.edges);
            setSelectedNodeId((cur) => cur ?? first.nodes[0]?.id ?? null);
          } else {
            setRootNode(null);
            setGraphNodes([]);
            setGraphEdges([]);
          }
          setTruncated(Boolean(cyc.truncated) || cyc.total > cyc.items.length);
          setTruncationReason(
            cyc.truncation_reason ??
              (cyc.total > cyc.items.length
                ? `Showing first ${cyc.items.length} of ${cyc.total} strongly connected cycles.`
                : null),
          );
          setImpactData(null);
          return;
        }

        if (viewMode === "impact") {
          const targetId = focusNodeId ?? summary?.top_depended_files[0]?.id;
          if (!targetId) {
            setImpactData(null);
            setGraphNodes([]);
            setGraphEdges([]);
            return;
          }
          const imp = await getGraphImpact(
            repoId,
            {
              nodeId: targetId,
              maxDepth: Math.min(depth, 4),
              edgeTypes: enabledEdgeTypes.length < 4 ? enabledEdgeTypes : undefined,
              snapshotId,
            },
            signal,
          );
          setImpactData(imp);
          const mergedNodes = [
            imp.target_node,
            ...imp.direct_dependents,
            ...imp.transitive_dependents,
          ];
          setRootNode(imp.target_node);
          setGraphNodes(mergedNodes);
          setGraphEdges(imp.edges);
          setSelectedNodeId(imp.target_node.id);
          setTruncated(imp.truncated);
          setTruncationReason(
            imp.truncated
              ? "Impact blast radius reached the configured node limit."
              : null,
          );
          return;
        }

        const direction: GraphDirection =
          viewMode === "outgoing"
            ? "outgoing"
            : viewMode === "incoming"
              ? "incoming"
              : "both";
        const nb = await getGraphNeighborhood(
          repoId,
          {
            nodeId: focusNodeId ?? undefined,
            direction,
            depth,
            edgeTypes: enabledEdgeTypes.length < 4 ? enabledEdgeTypes : undefined,
            language: languageFilter || undefined,
            includeExternal,
            includeUnresolved,
            maxNodes,
            maxEdges: maxNodes * 3,
            snapshotId,
          },
          signal,
        );
        setImpactData(null);
        setCycleScope(nb.cycle_analysis_scope ?? "local_subgraph");
        setRootNode(nb.root_node);
        setGraphNodes(nb.nodes);
        setGraphEdges(nb.edges);
        setTruncated(nb.truncated);
        setTruncationReason(nb.truncation_reason);
        setSelectedNodeId((cur) => {
          if (cur && nb.nodes.some((n) => n.id === cur)) return cur;
          return nb.root_node?.id ?? nb.nodes[0]?.id ?? null;
        });
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setGraphError(err instanceof Error ? err.message : "Failed to load dependency graph.");
      } finally {
        if (!signal?.aborted) setGraphLoading(false);
      }
    },
    [
      repoId,
      snapshotId,
      viewMode,
      focusNodeId,
      depth,
      maxNodes,
      languageFilter,
      enabledEdgeTypes,
      includeExternal,
      includeUnresolved,
      summary,
    ],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadGraphView(controller.signal);
    return () => controller.abort();
  }, [loadGraphView, refreshToken]);

  async function handleNodeSearch(e: React.FormEvent) {
    e.preventDefault();
    if (!snapshotId || !searchQuery.trim()) {
      setSearchResults([]);
      return;
    }
    setSearchingNodes(true);
    try {
      const res = await searchGraphNodes(repoId, {
        q: searchQuery.trim(),
        language: languageFilter || undefined,
        includeExternal,
        includeUnresolved,
        limit: 12,
        snapshotId,
      });
      setSearchResults(res.items);
    } catch {
      setSearchResults([]);
    } finally {
      setSearchingNodes(false);
    }
  }

  function toggleEdgeType(et: GraphEdgeType) {
    setEnabledEdgeTypes((prev) => {
      if (prev.includes(et)) {
        if (prev.length === 1) return prev;
        return prev.filter((item) => item !== et);
      }
      return [...prev, et];
    });
  }

  const layoutMap = useMemo(
    () => computeDeterministicGraphLayout(graphNodes, graphEdges, rootNode?.id ?? null),
    [graphNodes, graphEdges, rootNode],
  );

  const selectedNode = useMemo(
    () => graphNodes.find((n) => n.id === selectedNodeId) ?? rootNode ?? null,
    [graphNodes, selectedNodeId, rootNode],
  );

  const selectedOutgoing = useMemo(
    () => (selectedNode ? graphEdges.filter((e) => e.source_node_id === selectedNode.id) : []),
    [graphEdges, selectedNode],
  );
  const selectedIncoming = useMemo(
    () => (selectedNode ? graphEdges.filter((e) => e.target_node_id === selectedNode.id) : []),
    [graphEdges, selectedNode],
  );

  if (!snapshotId) {
    return (
      <div className="surface-muted mt-4 rounded-lg p-6 text-center text-sm">
        <p className="font-semibold">No Completed Snapshot Available</p>
        <p className="text-secondary mt-1 text-xs">
          Dependency graph exploration becomes available after an indexing snapshot completes.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-4 pt-4">
      {/* Graph Summary Bar */}
      {summaryLoading && !summary && (
        <div role="status" className="surface-muted flex items-center gap-2 rounded-lg p-3 text-xs">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          <span>Loading repository dependency graph summary…</span>
        </div>
      )}

      {summaryError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-400"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{summaryError}</span>
        </div>
      )}

      {summary && (
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
          <div className="surface-muted rounded-lg p-3">
            <p className="text-secondary text-[11px] uppercase tracking-wider">Graph Nodes</p>
            <p className="mt-0.5 font-mono text-lg font-bold">{summary.total_nodes}</p>
            <p className="text-secondary text-[11px]">
              {summary.node_counts_by_type.file ?? 0} files ·{" "}
              {summary.node_counts_by_type.symbol ?? 0} symbols
            </p>
          </div>
          <div className="surface-muted rounded-lg p-3">
            <p className="text-secondary text-[11px] uppercase tracking-wider">Dependency Edges</p>
            <p className="mt-0.5 font-mono text-lg font-bold">{summary.total_edges}</p>
            <p className="text-secondary text-[11px]">
              {summary.edge_counts_by_type.imports ?? 0} imports ·{" "}
              {summary.edge_counts_by_type.calls ?? 0} calls
            </p>
          </div>
          <div className="surface-muted rounded-lg p-3">
            <p className="text-secondary text-[11px] uppercase tracking-wider">Resolution</p>
            <p className="mt-0.5 font-mono text-lg font-bold">
              {summary.edge_counts_by_target_kind.internal ?? 0} int
            </p>
            <p className="text-secondary text-[11px]">
              {summary.edge_counts_by_target_kind.external ?? 0} ext ·{" "}
              {summary.edge_counts_by_target_kind.unresolved ?? 0} unres
            </p>
          </div>
          <div className="surface-muted rounded-lg p-3">
            <p className="text-secondary text-[11px] uppercase tracking-wider">Dependency Cycles</p>
            <p className="mt-0.5 flex items-center gap-1.5 font-mono text-lg font-bold">
              <RefreshCw
                className={`h-4 w-4 ${
                  summary.cycle_summary_truncated || summary.cycle_count === null
                    ? "text-amber-600 dark:text-amber-400"
                    : summary.cycle_count > 0
                      ? "text-rose-600 dark:text-rose-400"
                      : "text-emerald-600 dark:text-emerald-400"
                }`}
                aria-hidden="true"
              />
              <span>{summary.cycle_count === null ? "Unknown" : summary.cycle_count}</span>
            </p>
            <p className="text-secondary text-[11px]">
              {summary.cycle_summary_truncated || summary.cyclic_node_count === null ? (
                <span>
                  Legacy scan truncated (
                  {summary.file_cycle_count === null ? "?" : (summary.file_cycle_count ?? "?")} file ·{" "}
                  {summary.symbol_cycle_count === null ? "?" : (summary.symbol_cycle_count ?? "?")} symbol)
                </span>
              ) : (
                <span>
                  {summary.cyclic_node_count} cyclic nodes (
                  {summary.file_cycle_count ?? summary.cycle_count ?? 0} file ·{" "}
                  {summary.symbol_cycle_count ?? 0} symbol)
                </span>
              )}
            </p>
          </div>
          <div className="surface-muted rounded-lg p-3">
            <p className="text-secondary text-[11px] uppercase tracking-wider">Top Hub File</p>
            <p className="mt-0.5 truncate font-mono text-xs font-semibold">
              {summary.top_depended_files[0]?.label ?? "—"}
            </p>
            <p className="text-secondary text-[11px]">
              {summary.top_depended_files[0]
                ? `${summary.top_depended_files[0].in_degree} incoming refs`
                : "No file hubs"}
            </p>
          </div>
        </div>
      )}

      {/* Search, View Mode & Filters */}
      <div className="surface-muted space-y-3 rounded-lg p-4">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <form onSubmit={handleNodeSearch} className="flex flex-wrap items-end gap-2">
            <div className="flex flex-col gap-1">
              <label htmlFor={searchInputId} className="text-xs font-medium">
                Search File or Symbol Node
              </label>
              <input
                id={searchInputId}
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="e.g. signer.py or derive_key"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                className="surface-card min-h-10 w-64 rounded-md px-3 py-1.5 text-xs"
              />
            </div>
            <button
              type="submit"
              disabled={searchingNodes}
              className="inline-flex min-h-10 items-center gap-1.5 rounded-md bg-sky-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-800 disabled:opacity-50 dark:bg-sky-500 dark:text-slate-950"
            >
              <Search className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Find Node</span>
            </button>
          </form>

          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Graph view mode">
            {(
              [
                ["neighborhood", "Neighborhood"],
                ["outgoing", "Outgoing"],
                ["incoming", "Incoming"],
                ["impact", "Impact Mode"],
                ["cycles", "Cycles"],
              ] as [GraphViewMode, string][]
            ).map(([modeKey, label]) => {
              const active = viewMode === modeKey;
              return (
                <button
                  key={modeKey}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setViewMode(modeKey)}
                  className={`min-h-10 rounded-md px-3 py-1.5 text-xs font-semibold ${
                    active
                      ? "bg-sky-700 text-white dark:bg-sky-500 dark:text-slate-950"
                      : "surface-card hover:bg-current/5"
                  }`}
                >
                  {label}
                </button>
              );
            })}
          </div>
        </div>

        {searchResults.length > 0 && (
          <div className="surface-card rounded-md p-2.5">
            <div className="mb-1.5 flex items-center justify-between text-[11px]">
              <span className="text-secondary font-semibold">
                Matching Nodes ({searchResults.length})
              </span>
              <button
                type="button"
                onClick={() => setSearchResults([])}
                className="text-secondary hover:underline"
              >
                Dismiss
              </button>
            </div>
            <ul className="flex flex-wrap gap-1.5">
              {searchResults.map((node) => (
                <li key={node.id}>
                  <button
                    type="button"
                    onClick={() => {
                      setFocusNodeId(node.id);
                      setSelectedNodeId(node.id);
                      setSearchResults([]);
                      if (viewMode === "cycles") setViewMode("neighborhood");
                    }}
                    className="surface-muted inline-flex min-h-8 items-center gap-1.5 rounded px-2.5 py-1 font-mono text-[11px] hover:border-sky-500"
                  >
                    <span className="rounded bg-current/10 px-1 text-[10px] uppercase">
                      {node.node_type}
                    </span>
                    <span>{node.label}</span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-4 border-t border-current/10 pt-3 text-xs">
          <div className="flex items-center gap-1.5">
            <label htmlFor={langSelectId} className="font-medium">
              Language:
            </label>
            <select
              id={langSelectId}
              value={languageFilter}
              onChange={(e) => setLanguageFilter(e.target.value)}
              className="surface-card min-h-9 rounded px-2 py-1 text-xs"
            >
              <option value="">All languages</option>
              {languages.map((l) => (
                <option key={l.language} value={l.language}>
                  {l.language}
                </option>
              ))}
            </select>
          </div>

          <div className="flex items-center gap-1.5">
            <label htmlFor={depthSelectId} className="font-medium">
              Depth:
            </label>
            <select
              id={depthSelectId}
              value={depth}
              onChange={(e) => setDepth(Number(e.target.value))}
              className="surface-card min-h-9 rounded px-2 py-1 text-xs"
            >
              <option value={1}>1 hop</option>
              <option value={2}>2 hops</option>
              <option value={3}>3 hops</option>
              <option value={4}>4 hops</option>
            </select>
          </div>

          <div className="flex items-center gap-1.5">
            <label htmlFor={maxNodesSelectId} className="font-medium">
              Node cap:
            </label>
            <select
              id={maxNodesSelectId}
              value={maxNodes}
              onChange={(e) => setMaxNodes(Number(e.target.value))}
              className="surface-card min-h-9 rounded px-2 py-1 text-xs"
            >
              <option value={40}>40 nodes</option>
              <option value={60}>60 nodes</option>
              <option value={120}>120 nodes</option>
              <option value={200}>200 nodes</option>
            </select>
          </div>

          <fieldset className="flex flex-wrap items-center gap-2.5">
            <legend className="visually-hidden">Filter dependency edge types</legend>
            {ALL_EDGE_TYPES.map((et) => (
              <label key={et} className="inline-flex items-center gap-1 font-mono text-[11px]">
                <input
                  type="checkbox"
                  checked={enabledEdgeTypes.includes(et)}
                  onChange={() => toggleEdgeType(et)}
                />
                <span>{et}</span>
              </label>
            ))}
          </fieldset>

          <label className="inline-flex items-center gap-1 text-[11px]">
            <input
              type="checkbox"
              checked={includeExternal}
              onChange={(e) => setIncludeExternal(e.target.checked)}
            />
            <span>External</span>
          </label>
          <label className="inline-flex items-center gap-1 text-[11px]">
            <input
              type="checkbox"
              checked={includeUnresolved}
              onChange={(e) => setIncludeUnresolved(e.target.checked)}
            />
            <span>Unresolved</span>
          </label>
        </div>
      </div>

      {/* Bounded Large-Graph Notice or Impact Mode Disclaimer */}
      {truncated && truncationReason && (
        <div
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs"
        >
          <div className="flex items-center gap-2">
            <Info className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden="true" />
            <span>
              <strong>Bounded View:</strong> {truncationReason} Showing {graphNodes.length} nodes
              and {graphEdges.length} edges.
            </span>
          </div>
          {viewMode !== "cycles" && maxNodes < 200 && (
            <button
              type="button"
              onClick={() => setMaxNodes((m) => Math.min(200, m + 60))}
              className="surface-card min-h-8 rounded px-2.5 py-1 text-[11px] font-semibold"
            >
              Expand Node Cap
            </button>
          )}
        </div>
      )}

      {viewMode === "impact" && impactData && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="font-semibold">
              Static Blast Radius for <code className="font-mono">{impactData.target_node.label}</code>
            </p>
            <p className="font-mono">
              {impactData.direct_dependents_count} direct ·{" "}
              {impactData.transitive_dependents_count} transitive ·{" "}
              {impactData.affected_file_count}/{impactData.total_internal_files} files (
              {(impactData.blast_radius_ratio * 100).toFixed(1)}%)
            </p>
          </div>
          <p className="text-secondary mt-1 text-[11px]">{impactData.disclaimer}</p>
        </div>
      )}

      {/* Main Canvas + Inspector Grid */}
      {graphError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-xs text-rose-700 dark:text-rose-400"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{graphError}</span>
        </div>
      )}

      {!graphLoading && !graphError && graphNodes.length === 0 ? (
        <div className="surface-muted rounded-lg p-8 text-center text-sm">
          <GitFork className="text-secondary mx-auto h-6 w-6" aria-hidden="true" />
          <p className="mt-2 font-semibold">
            {viewMode === "cycles"
              ? "No Cyclic Dependencies Detected"
              : "No Dependency Nodes Match Current Filters"}
          </p>
          <p className="text-secondary mt-1 text-xs">
            {viewMode === "cycles"
              ? "Tarjan strongly connected component analysis found zero internal dependency cycles in this snapshot."
              : "Try enabling additional edge types, external/unresolved nodes, or clearing the language filter."}
          </p>
        </div>
      ) : (
        <div className="grid gap-4 lg:grid-cols-3">
          {/* Interactive SVG Canvas */}
          <div className="surface-muted relative flex flex-col overflow-hidden rounded-lg lg:col-span-2">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-current/10 px-3 py-2 text-xs">
              <div className="flex flex-wrap items-center gap-3">
                <span className="font-semibold">
                  {rootNode ? `Focus: ${rootNode.label}` : "Dependency Neighborhood"}
                </span>
                <span className="text-secondary font-mono text-[11px]">
                  {graphNodes.length} nodes · {graphEdges.length} edges
                </span>
              </div>
              <div className="flex items-center gap-1" role="group" aria-label="Graph zoom controls">
                <button
                  type="button"
                  aria-label="Zoom out graph"
                  onClick={() => setZoom((z) => Math.max(0.45, Number((z - 0.15).toFixed(2))))}
                  className="surface-card inline-flex min-h-8 min-w-8 items-center justify-center rounded p-1"
                >
                  <ZoomOut className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <span className="min-w-12 text-center font-mono text-[11px]">
                  {Math.round(zoom * 100)}%
                </span>
                <button
                  type="button"
                  aria-label="Zoom in graph"
                  onClick={() => setZoom((z) => Math.min(2.2, Number((z + 0.15).toFixed(2))))}
                  className="surface-card inline-flex min-h-8 min-w-8 items-center justify-center rounded p-1"
                >
                  <ZoomIn className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  aria-label="Reset graph zoom and pan"
                  onClick={() => {
                    setZoom(1);
                    setPan({ x: 0, y: 0 });
                  }}
                  className="surface-card inline-flex min-h-8 items-center gap-1 rounded px-2 py-1 text-[11px]"
                >
                  <Maximize2 className="h-3 w-3" aria-hidden="true" />
                  <span>Reset</span>
                </button>
              </div>
            </div>

            <div className="relative h-[460px] w-full select-none overflow-hidden">
              {graphLoading && (
                <div
                  role="status"
                  className="bg-black/20 absolute inset-0 z-10 flex items-center justify-center backdrop-blur-[1px]"
                >
                  <span className="surface-card inline-flex items-center gap-2 rounded-md px-3 py-2 text-xs font-semibold">
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>Updating dependency graph…</span>
                  </span>
                </div>
              )}

              <svg
                role="img"
                aria-label={`Interactive dependency graph centered on ${rootNode?.label ?? "repository"} with ${graphNodes.length} nodes and ${graphEdges.length} edges`}
                viewBox={`0 0 ${graphCanvasSize(layoutMap).width} ${graphCanvasSize(layoutMap).height}`}
                className="h-full w-full cursor-grab active:cursor-grabbing"
                onWheel={(e) => {
                  e.preventDefault();
                  const delta = e.deltaY < 0 ? 0.1 : -0.1;
                  setZoom((z) => Math.max(0.45, Math.min(2.2, Number((z + delta).toFixed(2)))));
                }}
                onPointerDown={(e) => {
                  const target = e.target as Element;
                  if (target.closest("[data-graph-node='true']")) return;
                  dragStateRef.current = {
                    active: true,
                    startX: e.clientX,
                    startY: e.clientY,
                    origPanX: pan.x,
                    origPanY: pan.y,
                  };
                  e.currentTarget.setPointerCapture(e.pointerId);
                }}
                onPointerMove={(e) => {
                  if (!dragStateRef.current.active) return;
                  const dx = e.clientX - dragStateRef.current.startX;
                  const dy = e.clientY - dragStateRef.current.startY;
                  setPan({
                    x: dragStateRef.current.origPanX + dx,
                    y: dragStateRef.current.origPanY + dy,
                  });
                }}
                onPointerUp={(e) => {
                  if (dragStateRef.current.active) {
                    dragStateRef.current.active = false;
                    e.currentTarget.releasePointerCapture(e.pointerId);
                  }
                }}
              >
                <defs>
                  <marker
                    id="dep-arrow"
                    viewBox="0 0 10 10"
                    refX="9"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" className="fill-current text-slate-500" />
                  </marker>
                </defs>

                <g
                  transform={`translate(${pan.x}, ${pan.y}) translate(${graphCanvasSize(layoutMap).width / 2}, ${
                    graphCanvasSize(layoutMap).height / 2
                  }) scale(${zoom}) translate(${-graphCanvasSize(layoutMap).width / 2}, ${
                    -graphCanvasSize(layoutMap).height / 2
                  })`}
                >
                  {/* Edges */}
                  {graphEdges.map((edge) => {
                    const src = layoutMap.get(edge.source_node_id);
                    const tgt = layoutMap.get(edge.target_node_id);
                    if (!src || !tgt) return null;
                    const highlighted =
                      selectedNode &&
                      (edge.source_node_id === selectedNode.id ||
                        edge.target_node_id === selectedNode.id);
                    const dashed =
                      edge.target_kind !== "internal" || edge.edge_type === "implements";
                    return (
                      <line
                        key={edge.id}
                        x1={src.x}
                        y1={src.y}
                        x2={tgt.x}
                        y2={tgt.y}
                        className={edgeStrokeClass(edge)}
                        strokeWidth={highlighted ? 2.4 : 1.4}
                        strokeOpacity={highlighted || !selectedNode ? 0.85 : 0.35}
                        strokeDasharray={dashed ? "5 4" : undefined}
                        markerEnd="url(#dep-arrow)"
                      >
                        <title>
                          {`${edge.source_label} --${edge.edge_type}--> ${edge.target_label} (${edge.resolution_status})`}
                        </title>
                      </line>
                    );
                  })}

                  {/* Nodes */}
                  {graphNodes.map((node) => {
                    const pos = layoutMap.get(node.id);
                    if (!pos) return null;
                    const isSelected = selectedNode?.id === node.id;
                    const isRoot = rootNode?.id === node.id;
                    const style = nodeAccentClasses(node, isSelected, isRoot);
                    const rx = node.node_type === "symbol" ? 15 : 6;
                    const width = Math.max(96, Math.min(180, pos.shortLabel.length * 6.8 + 26));
                    const height = 30;
                    return (
                      <g
                        key={node.id}
                        data-graph-node="true"
                        role="button"
                        tabIndex={0}
                        aria-label={`${style.badgeText} node ${node.label}. ${node.in_degree} incoming, ${node.out_degree} outgoing.`}
                        aria-pressed={isSelected}
                        transform={`translate(${pos.x}, ${pos.y})`}
                        className="cursor-pointer outline-none"
                        onClick={() => setSelectedNodeId(node.id)}
                        onDoubleClick={() => {
                          setFocusNodeId(node.id);
                          setSelectedNodeId(node.id);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            setSelectedNodeId(node.id);
                          }
                        }}
                      >
                        {node.in_cycle && (
                          <rect
                            x={-width / 2 - 4}
                            y={-height / 2 - 4}
                            width={width + 8}
                            height={height + 8}
                            rx={rx + 3}
                            className="fill-none stroke-rose-500/80"
                            strokeWidth={1.5}
                            strokeDasharray="3 2"
                          />
                        )}
                        <rect
                          x={-width / 2}
                          y={-height / 2}
                          width={width}
                          height={height}
                          rx={rx}
                          fill="var(--surface-card)"
                        />
                        <rect
                          x={-width / 2}
                          y={-height / 2}
                          width={width}
                          height={height}
                          rx={rx}
                          className={`${style.fill} ${style.stroke}`}
                          strokeWidth={isSelected || isRoot ? 2.4 : 1.4}
                          strokeDasharray={
                            node.is_external || node.is_unresolved ? "4 3" : undefined
                          }
                        />
                        <text
                          textAnchor="middle"
                          dominantBaseline="central"
                          className="fill-current font-mono text-[10.5px] font-medium"
                        >
                          {pos.shortLabel}
                        </text>
                        <title>
                          {`${node.label} [${style.badgeText}] (${node.in_degree} in / ${node.out_degree} out)`}
                        </title>
                      </g>
                    );
                  })}
                </g>
              </svg>
            </div>

            {/* Visual Legend (Icon + Shape + Text, never color alone) */}
            <div className="flex flex-wrap items-center gap-3 border-t border-current/10 px-3 py-2 text-[11px]">
              <span className="inline-flex items-center gap-1">
                <span className="inline-block h-2.5 w-3.5 rounded-sm border border-sky-600 bg-sky-500/20" />
                File (Internal)
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="inline-block h-2.5 w-3.5 rounded-full border border-emerald-600 bg-emerald-500/20" />
                Symbol (Internal)
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="inline-block h-2.5 w-3.5 rounded-sm border border-dashed border-indigo-500 bg-indigo-500/15" />
                External
              </span>
              <span className="inline-flex items-center gap-1">
                <AlertTriangle className="h-3 w-3 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                Unresolved
              </span>
              <span className="inline-flex items-center gap-1">
                <RefreshCw className="h-3 w-3 text-rose-600 dark:text-rose-400" aria-hidden="true" />
                {cycleScope === "full_snapshot"
                  ? "Cycle (Snapshot SCC)"
                  : "Cycle (Local Subgraph SCC)"}
              </span>
            </div>
          </div>

          {/* Right Inspector Sidebar */}
          <aside
            aria-label="Selected dependency node details"
            className="surface-muted flex flex-col gap-3 rounded-lg p-4"
          >
            {selectedNode ? (
              <>
                <div className="border-b border-current/10 pb-3">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="surface-card rounded px-1.5 py-0.5 font-mono text-[10px] uppercase">
                      {selectedNode.node_type}
                    </span>
                    {selectedNode.language && (
                      <span className="surface-card rounded px-1.5 py-0.5 font-mono text-[10px]">
                        {selectedNode.language}
                      </span>
                    )}
                    {selectedNode.in_cycle && (
                      <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300">
                        <RefreshCw className="h-2.5 w-2.5" aria-hidden="true" />
                        {cycleScope === "full_snapshot" ? "In Snapshot Cycle" : "In Local Cycle"}
                      </span>
                    )}
                    {!selectedNode.in_cycle && selectedNode.snapshot_in_cycle && (
                      <span className="inline-flex items-center gap-1 rounded bg-rose-500/10 px-1.5 py-0.5 text-[10px] font-medium text-rose-700 dark:text-rose-300">
                        <RefreshCw className="h-2.5 w-2.5" aria-hidden="true" />
                        Snapshot Cycle Member ({selectedNode.scc_id ?? "SCC"})
                      </span>
                    )}
                    {selectedNode.is_external && (
                      <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700 dark:text-indigo-300">
                        External
                      </span>
                    )}
                    {selectedNode.is_unresolved && (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300">
                        Unresolved
                      </span>
                    )}
                  </div>
                  <h3 className="mt-2 break-all font-mono text-xs font-bold">
                    {selectedNode.label}
                  </h3>
                  {selectedNode.file_path && (
                    <p className="text-secondary mt-1 font-mono text-[11px]">
                      {selectedNode.file_path}
                      {selectedNode.start_line
                        ? ` (L${selectedNode.start_line}–L${
                            selectedNode.end_line ?? selectedNode.start_line
                          })`
                        : ""}
                    </p>
                  )}
                  <p className="text-secondary mt-1 font-mono text-[11px]">
                    In-degree: {selectedNode.in_degree} · Out-degree: {selectedNode.out_degree}
                  </p>
                </div>

                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setFocusNodeId(selectedNode.id);
                      if (viewMode === "cycles") setViewMode("neighborhood");
                    }}
                    className="inline-flex min-h-9 items-center gap-1 rounded bg-sky-700 px-2.5 py-1 text-[11px] font-semibold text-white dark:bg-sky-500 dark:text-slate-950"
                  >
                    <Compass className="h-3 w-3" aria-hidden="true" />
                    <span>Center Graph</span>
                  </button>
                  {!selectedNode.is_external && !selectedNode.is_unresolved && (
                    <button
                      type="button"
                      onClick={() => {
                        setFocusNodeId(selectedNode.id);
                        setViewMode("impact");
                      }}
                      className="surface-card inline-flex min-h-9 items-center gap-1 rounded px-2.5 py-1 text-[11px] font-semibold"
                    >
                      <span>Analyze Impact</span>
                    </button>
                  )}
                  {selectedNode.github_url && (
                    <a
                      href={selectedNode.github_url}
                      target="_blank"
                      rel="noreferrer"
                      className="surface-card inline-flex min-h-9 items-center gap-1 rounded px-2.5 py-1 text-[11px] font-semibold hover:underline"
                    >
                      <span>Source</span>
                      <ExternalLink className="h-3 w-3" aria-hidden="true" />
                    </a>
                  )}
                </div>

                <div className="max-h-56 space-y-3 overflow-y-auto pr-1 text-xs">
                  <div>
                    <h4 className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wider">
                      <ArrowUpRight className="h-3.5 w-3.5 text-sky-600" aria-hidden="true" />
                      <span>Outgoing ({selectedOutgoing.length})</span>
                    </h4>
                    <ul className="mt-1 space-y-1">
                      {selectedOutgoing.slice(0, 15).map((e) => (
                        <li key={e.id} className="surface-card rounded p-1.5 font-mono text-[11px]">
                          <div className="flex items-center justify-between gap-1">
                            <button
                              type="button"
                              onClick={() => setSelectedNodeId(e.target_node_id)}
                              className="truncate text-left font-semibold hover:underline"
                            >
                              {e.target_label}
                            </button>
                            <span className="text-secondary shrink-0 text-[10px]">
                              {e.edge_type}
                            </span>
                          </div>
                          <div className="text-secondary mt-0.5 flex items-center justify-between text-[10px]">
                            <span>
                              {e.source_start_line ? `L${e.source_start_line}` : "—"} ·{" "}
                              {e.resolution_status} ({Math.round(e.confidence * 100)}%)
                            </span>
                            {e.source_github_url && (
                              <a
                                href={e.source_github_url}
                                target="_blank"
                                rel="noreferrer"
                                className="hover:underline"
                              >
                                Line
                              </a>
                            )}
                          </div>
                        </li>
                      ))}
                      {selectedOutgoing.length === 0 && (
                        <li className="text-secondary text-[11px]">No outgoing edges in view.</li>
                      )}
                    </ul>
                  </div>

                  <div>
                    <h4 className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wider">
                      <ArrowDownLeft className="h-3.5 w-3.5 text-emerald-600" aria-hidden="true" />
                      <span>Incoming ({selectedIncoming.length})</span>
                    </h4>
                    <ul className="mt-1 space-y-1">
                      {selectedIncoming.slice(0, 15).map((e) => (
                        <li key={e.id} className="surface-card rounded p-1.5 font-mono text-[11px]">
                          <div className="flex items-center justify-between gap-1">
                            <button
                              type="button"
                              onClick={() => setSelectedNodeId(e.source_node_id)}
                              className="truncate text-left font-semibold hover:underline"
                            >
                              {e.source_label}
                            </button>
                            <span className="text-secondary shrink-0 text-[10px]">
                              {e.edge_type}
                            </span>
                          </div>
                          <div className="text-secondary mt-0.5 text-[10px]">
                            {e.source_start_line ? `L${e.source_start_line}` : "—"} ·{" "}
                            {e.resolution_status}
                          </div>
                        </li>
                      ))}
                      {selectedIncoming.length === 0 && (
                        <li className="text-secondary text-[11px]">No incoming edges in view.</li>
                      )}
                    </ul>
                  </div>
                </div>
              </>
            ) : (
              <p className="text-secondary text-xs">
                Select any node in the graph to inspect its dependencies, provenance, and blast radius.
              </p>
            )}

            {viewMode === "cycles" && cyclesData.length > 0 && (
              <div className="border-t border-current/10 pt-2">
                <h4 className="text-[11px] font-semibold uppercase tracking-wider">
                  Detected Cycles ({cyclesTotal})
                </h4>
                <ul className="mt-1.5 max-h-32 space-y-1 overflow-y-auto">
                  {cyclesData.map((cyc) => (
                    <li key={cyc.cycle_id}>
                      <button
                        type="button"
                        onClick={() => {
                          setGraphNodes(cyc.nodes);
                          setGraphEdges(cyc.edges);
                          setRootNode(cyc.nodes[0] ?? null);
                          setSelectedNodeId(cyc.nodes[0]?.id ?? null);
                        }}
                        className="surface-card w-full rounded px-2 py-1 text-left font-mono text-[11px] hover:border-rose-500"
                      >
                        {cyc.cycle_id}: {cyc.node_count} nodes · {cyc.edge_count} edges
                        {(cyc.nodes_truncated || cyc.edges_truncated) && " (capped)"}
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
