"""Job dependency graph helpers: ordering, cycle detection, reachability.

Graphs are given as ``{node: [nodes it runs after]}``. The input mapping's
iteration order is the declaration order, and it breaks ties, so the run order
is stable and matches how jobs are written in the config.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping


class CycleError(ValueError):
    def __init__(self, cycle: list[str]) -> None:
        self.cycle = cycle
        super().__init__("dependency cycle: " + " -> ".join(cycle))


def find_cycle(deps: Mapping[str, Iterable[str]]) -> list[str] | None:
    """Return one cycle as a closed path (``[a, b, a]``), or None. Unknown nodes are ignored."""
    graph = {n: [d for d in ds if d in deps] for n, ds in deps.items()}
    white, grey, black = 0, 1, 2
    color = dict.fromkeys(graph, white)
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = grey
        stack.append(node)
        for dep in graph[node]:
            if color[dep] == grey:
                return [*stack[stack.index(dep) :], dep]
            if color[dep] == white and (found := visit(dep)):
                return found
        stack.pop()
        color[node] = black
        return None

    for node in graph:
        if color[node] == white and (found := visit(node)):
            return found
    return None


def topo_order(deps: Mapping[str, Iterable[str]]) -> list[str]:
    """Dependencies first; among ready nodes, earliest-declared first.

    Raises CycleError on cycles and KeyError on unknown dependencies.
    """
    graph = {n: list(ds) for n, ds in deps.items()}
    for node, ds in graph.items():
        for d in ds:
            if d not in graph:
                raise KeyError(f"{node!r} depends on unknown {d!r}")
    if cycle := find_cycle(graph):
        raise CycleError(cycle)
    done: set[str] = set()
    order: list[str] = []
    while len(order) < len(graph):
        for node, ds in graph.items():
            if node not in done and all(d in done for d in ds):
                done.add(node)
                order.append(node)
                break
    return order


def ancestors(deps: Mapping[str, Iterable[str]], node: str) -> set[str]:
    """Everything ``node`` transitively runs after."""
    seen: set[str] = set()
    todo = list(deps.get(node, ()))
    while todo:
        cur = todo.pop()
        if cur not in seen:
            seen.add(cur)
            todo.extend(deps.get(cur, ()))
    return seen


def descendants(deps: Mapping[str, Iterable[str]], node: str) -> set[str]:
    """Everything that transitively runs after ``node``."""
    return {n for n in deps if node in ancestors(deps, n)}
