import type { GraphEdgeItem, GraphNodeItem } from "../api/graph";

export interface PositionedGraphNode {
  node: GraphNodeItem;
  x: number;
  y: number;
  shortLabel: string;
}

export const GRAPH_CANVAS_WIDTH = 920;
export const GRAPH_CANVAS_HEIGHT = 540;

export function shortenNodeLabel(label: string): string {
  if (label.length <= 26) return label;
  const slashIdx = label.lastIndexOf("/");
  if (slashIdx >= 0 && label.length - slashIdx <= 24) {
    return `…/${label.slice(slashIdx + 1)}`;
  }
  return `${label.slice(0, 23)}…`;
}

export function computeDeterministicGraphLayout(
  nodes: GraphNodeItem[],
  edges: GraphEdgeItem[],
  rootId: string | null,
): Map<string, PositionedGraphNode> {
  const positions = new Map<string, PositionedGraphNode>();
  if (nodes.length === 0) return positions;

  const byDepth = new Map<number, GraphNodeItem[]>();
  for (const node of nodes) {
    const d = node.id === rootId ? 0 : Math.max(1, node.depth || 1);
    const bucket = byDepth.get(d) ?? [];
    bucket.push(node);
    byDepth.set(d, bucket);
  }

  // Classify depth-1 nodes as incoming vs outgoing relative to root for visual clarity.
  const incomingToRoot = new Set<string>();
  const outgoingFromRoot = new Set<string>();
  if (rootId) {
    for (const e of edges) {
      if (e.target_node_id === rootId) incomingToRoot.add(e.source_node_id);
      if (e.source_node_id === rootId) outgoingFromRoot.add(e.target_node_id);
    }
  }

  const depths = Array.from(byDepth.keys()).sort((a, b) => a - b);
  const maxRows = Math.max(...Array.from(byDepth.values(), (bucket) => bucket.length));
  const height = Math.max(GRAPH_CANVAS_HEIGHT, maxRows * 54 + 80);

  for (const d of depths) {
    const ringNodes = [...(byDepth.get(d) ?? [])].sort((a, b) => {
      if (d === 1) {
        const aDir = incomingToRoot.has(a.id) && !outgoingFromRoot.has(a.id) ? 0 : 1;
        const bDir = incomingToRoot.has(b.id) && !outgoingFromRoot.has(b.id) ? 0 : 1;
        if (aDir !== bDir) return aDir - bDir;
      }
      if (a.is_external !== b.is_external) return a.is_external ? 1 : -1;
      return a.label.localeCompare(b.label) || a.id.localeCompare(b.id);
    });

    ringNodes.forEach((n, idx) => {
      // Distinct horizontal depth bands and padded rows accommodate all
      // bounded labels (180px wide) and 30px-high interactive hit targets.
      const x = 110 + depths.indexOf(d) * 220;
      const y = height / 2 + (idx - (ringNodes.length - 1) / 2) * 54;
      positions.set(n.id, {
        node: n,
        x,
        y,
        shortLabel: shortenNodeLabel(n.label),
      });
    });
  }

  return positions;
}


export function graphCanvasSize(positions: Map<string, PositionedGraphNode>) {
  const values = Array.from(positions.values());
  return {
    width: Math.max(GRAPH_CANVAS_WIDTH, ...values.map((node) => node.x + 110)),
    height: Math.max(GRAPH_CANVAS_HEIGHT, ...values.map((node) => node.y + 40)),
  };
}
