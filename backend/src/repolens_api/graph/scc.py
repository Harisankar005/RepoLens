"""Shared iterative Tarjan strongly connected component (SCC) computation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence


def compute_sccs[NodeKeyT](
    adj: Mapping[NodeKeyT, Sequence[NodeKeyT]],
    *,
    sort_key: Callable[[NodeKeyT], str] = str,
) -> list[list[NodeKeyT]]:
    """Iterative Tarjan's SCC algorithm returning cyclic components (size > 1 or self-loop)."""
    index_counter = 0
    indices: dict[NodeKeyT, int] = {}
    lowlink: dict[NodeKeyT, int] = {}
    on_stack: set[NodeKeyT] = set()
    stack: list[NodeKeyT] = []
    components: list[list[NodeKeyT]] = []

    all_nodes = sorted(adj.keys(), key=sort_key)
    for start in all_nodes:
        if start in indices:
            continue

        call_stack: list[tuple[NodeKeyT, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, idx = call_stack[-1]
            neighbors = adj.get(v, ())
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
                    scc: list[NodeKeyT] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        scc.append(w)
                        if w == v:
                            break
                    if len(scc) > 1 or (len(scc) == 1 and scc[0] in adj.get(scc[0], ())):
                        components.append(sorted(scc, key=sort_key))

    components.sort(key=lambda c: (-len(c), sort_key(c[0])))
    return components
