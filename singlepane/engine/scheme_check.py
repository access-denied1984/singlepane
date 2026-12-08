"""The scheme check, the graph part (spec §9): ends, reachability, defaults, cycles, limits. Pure."""
from dataclasses import dataclass

from . import cel

OWNER = "@owner"


@dataclass(frozen=True)
class Problem:
    level: str      # "error" | "warning"
    path: str       # like `workflows.task.edges.reviewer: no_go`
    key: str
    message: str


def _walk(expr):
    yield expr
    for value in vars(expr).values():
        for item in (value if isinstance(value, tuple) else (value,)):
            if hasattr(item, "__dataclass_fields__"):
                yield from _walk(item)


def _names(text):
    """(calls, names) of a condition: the called functions and the first parts of the names it reads."""
    calls, names = set(), set()
    for e in _walk(cel.parse(text)):
        if isinstance(e, cel.Call):
            calls.add(e.name)
        elif isinstance(e, cel.Name):
            names.add(e.parts[0])
    return calls, names


def _successors(scheme):
    out = {id: [] for id in scheme.nodes}
    for e in scheme.edges:
        if e.from_ in out:
            out[e.from_].append(e.to)
    return out


def _reach(roots, out):
    seen, stack = set(), [r for r in roots if r in out]
    while stack:
        id = stack.pop()
        if id in seen:
            continue
        seen.add(id)
        stack.extend(t for t in out[id] if t in out)
    return seen


def _cycle(nodes, out):
    """One cycle of the graph restricted to `nodes` as a list of ids, or None. Iterative three-colour DFS."""
    state, parent = {}, {}
    for root in sorted(nodes):
        if root in state:
            continue
        state[root] = 1
        stack = [(root, iter(sorted(t for t in out[root] if t in nodes)))]
        while stack:
            id, it = stack[-1]
            for t in it:
                if state.get(t) == 1:
                    cycle, cur = [t], id
                    while cur != t:
                        cycle.append(cur)
                        cur = parent[cur]
                    return cycle[::-1]
                if t not in state:
                    state[t], parent[t] = 1, id
                    stack.append((t, iter(sorted(u for u in out[t] if u in nodes))))
                    break
            else:
                state[id] = 2
                stack.pop()
    return None


def check_graph(scheme, live):
    top = f"workflows.{scheme.name}"
    nodes, problems = scheme.nodes, []

    def err(path, key, message, level="error"):
        problems.append(Problem(level, path, key, message))

    if scheme.start not in nodes:
        err(top, "start", f"start names no node: {scheme.start}")
    for e in sorted(scheme.edges, key=lambda e: e.id):
        path = f"{top}.edges.{e.id}"
        if e.from_ not in nodes:
            err(path, "from", f"names no node: {e.from_}")
        if e.to not in nodes and e.to != OWNER:
            err(path, "to", f"names no node: {e.to}")
        if e.when and e.from_ in nodes and nodes[e.from_].kind == "fork":
            err(path, "when", f"an edge of the fork {e.from_} carries no when")

    for id in sorted(nodes):
        node, path = nodes[id], f"{top}.nodes.{id}"
        mine = [e for e in scheme.edges if e.from_ == id]
        if any(e.when for e in mine):
            defaults = [e for e in mine if not e.when]
            if len(defaults) != 1:
                err(path, "edges", f"{id} has {len(defaults)} edges without when, it needs exactly one (the default)")
        if node.on_limit:
            target = nodes.get(node.on_limit)
            if target is None:
                err(path, "on_limit", f"names no node: {node.on_limit}")
            elif target.kind != "ask":
                err(path, "on_limit", f"on_limit {node.on_limit} is a {target.kind} node, it must be an ask")

    out = _successors(scheme)
    roots = [scheme.start] + [i.to for i in scheme.interrupts] + [i.after_abort for i in scheme.interrupts]
    for node in nodes.values():
        roots += [node.on_limit, *node.resets]
    reached = _reach(roots, out)
    for id in sorted(set(nodes) - reached):
        err(f"{top}.nodes.{id}", "id", f"{id} is not reachable from start, an interrupt, an on_limit or resets")

    # a node leaves through its edges and through its on_limit; the owner and an end are terminals
    leaving = {id: out[id] + ([nodes[id].on_limit] if nodes[id].on_limit else []) for id in nodes}
    back = {id: [] for id in nodes}
    for id, targets in leaving.items():
        for t in targets:
            if t in back:
                back[t].append(id)
    finish = [id for id, n in nodes.items() if n.kind == "end" or OWNER in leaving[id]]
    ok, stack = set(), list(finish)
    while stack:
        id = stack.pop()
        if id not in ok:
            ok.add(id)
            stack.extend(back[id])
    for id in sorted(set(nodes) - ok):
        err(f"{top}.nodes.{id}", "id", f"{id} reaches no end")

    def limited(node):
        has_limit = node.max_visits is not None or (node.role and live.rounds(node.role) is not None)
        return bool(has_limit and node.on_limit and node.on_limit in nodes and nodes[node.on_limit].kind == "ask")

    free = {id for id, n in nodes.items() if not limited(n)}
    cycle = _cycle(free, out)
    if cycle:
        err(top, "edges", "cycle without a limited node: " + " -> ".join(cycle + cycle[:1]))

    for i in scheme.interrupts:
        if not i.return_:
            continue
        path = f"{top}.interrupts.{i.id}"
        calls, names = _names(i.when)
        target = nodes.get(i.to)
        if "fired" not in calls and not (target and names & set(target.resets)):
            err(path, "when", "an interrupt that returns is bounded by neither fired(...) nor a fact its target changes",
                "warning")
    return problems
