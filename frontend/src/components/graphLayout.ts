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

  const cx = GRAPH_CANVAS_WIDTH / 2;
  const cy = GRAPH_CANVAS_HEIGHT / 2;

  const byDepth = new Map<number, GraphNodeItem[]>();
  for (const node of nodes) {
    const d = node.id === rootId ? 0 : Math.max(1, node.depth || 1);
    const bucket = byDepth.get(d);
    if (bucket) {
      bucket.push(node);
    } else {
      byDepth.set(d, [node]);
    }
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

  const rootNodes = byDepth.get(0) ?? [nodes[0]];
  for (const rn of rootNodes) {
    positions.set(rn.id, {
      node: rn,
      x: cx,
      y: cy,
      shortLabel: shortenNodeLabel(rn.label),
    });
  }

  const depths = Array.from(byDepth.keys())
    .filter((d) => d > 0)
    .sort((a, b) => a - b);

  for (const d of depths) {
    const ringNodes = [...(byDepth.get(d) ?? [])].sort((a, b) => {
      if (d === 1) {
        const aDir = incomingToRoot.has(a.id) && !outgoingFromRoot.has(a.id) ? 0 : 1;
        const bDir = incomingToRoot.has(b.id) && !outgoingFromRoot.has(b.id) ? 0 : 1;
        if (aDir !== bDir) return aDir - bDir;
      }
      if (a.is_external !== b.is_external) return a.is_external ? 1 : -1;
      return a.label.localeCompare(b.label);
    });

    const count = ringNodes.length;
    const baseRx = d === 1 ? Math.min(350, 200 + count * 3.5) : Math.min(410, 230 + (d - 1) * 110);
    const baseRy = d === 1 ? Math.min(220, 145 + count * 2.2) : Math.min(245, 165 + (d - 1) * 65);

    ringNodes.forEach((n, idx) => {
      const angle = (2 * Math.PI * idx) / Math.max(1, count) - Math.PI / 2;
      const stagger = count > 12 ? (idx % 2 === 0 ? 1.06 : 0.84) : 1.0;
      const x = Math.max(95, Math.min(GRAPH_CANVAS_WIDTH - 95, cx + baseRx * stagger * Math.cos(angle)));
      const y = Math.max(40, Math.min(GRAPH_CANVAS_HEIGHT - 40, cy + baseRy * stagger * Math.sin(angle)));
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
