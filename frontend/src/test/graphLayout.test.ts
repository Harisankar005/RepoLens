import { describe, expect, it } from "vitest";
import { type GraphNodeItem } from "../api/graph";
import { computeDeterministicGraphLayout, graphCanvasSize } from "../components/graphLayout";

function node(id: string, depth: number): GraphNodeItem {
  return { id, depth, label: id, is_external: false } as GraphNodeItem;
}

describe("dependency graph layout", () => {
  it("gives every chain and fan-out node a distinct hit target", () => {
    const nodes = [
      ...Array.from({ length: 5 }, (_, i) => node("chain" + i, i)),
      ...Array.from({ length: 20 }, (_, i) => node("branch" + i, 2)),
    ];
    const layout = computeDeterministicGraphLayout(nodes, [], "chain0");
    const reversed = computeDeterministicGraphLayout([...nodes].reverse(), [], "chain0");
    expect(layout.size).toBe(nodes.length);
    const size = graphCanvasSize(layout);
    for (const a of layout.values()) {
      expect(a).toEqual(reversed.get(a.node.id));
      expect(a.x + 90).toBeLessThanOrEqual(size.width);
      expect(a.y + 15).toBeLessThanOrEqual(size.height);
      for (const b of layout.values()) {
        if (a === b) continue;
        expect(Math.abs(a.x - b.x) >= 180 || Math.abs(a.y - b.y) >= 30).toBe(true);
      }
    }
  });
});
