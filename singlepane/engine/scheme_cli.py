"""`engine scheme check|show`: what the owner reads of a scheme before it runs (the settings do the loading and the check)."""
from dataclasses import fields

from . import refs, scheme_check
from .scheme import Node
from .settings import MACHINE, REPOSITORY, SHIPPED

LAYERS = (SHIPPED, REPOSITORY, MACHINE)


def check(loaded_for, repository, out):
    """One block per enabled workflow; a scheme the settings refuse is a `SettingsError` for the caller to print (exit 2)."""
    loaded = loaded_for(repository)
    for name in refs.enabled(loaded, repository):
        scheme = loaded.scheme(repository, name)
        if scheme is None:
            print(f"workflow {name}: not a scheme yet", file=out)
            continue
        print(f"workflow {name}", file=out)
        print(f"nodes: {len(scheme.nodes)}  edges: {len(scheme.edges)}  interrupts: {len(scheme.interrupts)}", file=out)
        for fact_name, fact in sorted(scheme_check.facts_used(scheme).items()):
            print(f"fact {fact_name}  ports {', '.join(fact.ports) or '-'}  cost {fact.cost.calls}/{fact.cost.rate}", file=out)
        print(f"needs_host: {', '.join(scheme_check.needs_host(scheme)) or '-'}", file=out)
    for problem in loaded.warnings:
        print(f"warning: {problem.path} {problem.key}: {problem.message}", file=out)
    return 0


def _layer(loaded, repository, path):
    """The highest layer that set a leaf of the entry at `path` (`workflows|<w>|edges|<id>`, segments), for the repository's view of it."""
    heads = [tuple(path.split("|"))]
    if repository:
        heads.append(("repositories", repository, "workflows", *heads[0][1:]))
    found = [loaded.layer(p) for p, parts in loaded.segments.items() if any(parts[:len(h)] == h and len(parts) > len(h) for h in heads)]
    return max(found, key=LAYERS.index) if found else None


def _edge_layer(loaded, repository, workflow, edge):
    """An edge written out has its own layer; one expanded from a node's shorthand (`next`, `passes`) has that of its node."""
    return (_layer(loaded, repository, f"workflows|{workflow}|edges|{edge.id}")
            or _layer(loaded, repository, f"workflows|{workflow}|nodes|{edge.from_}") or SHIPPED)


def show(loaded_for, repository, workflow, out):
    loaded = loaded_for(repository)
    scheme = loaded.scheme(repository, workflow)
    if scheme is None:
        print(f"workflow {workflow}: not a scheme yet", file=out)
        return 0
    print(f"workflow {workflow}  start {scheme.start}", file=out)
    for edge in sorted(scheme.edges, key=lambda e: e.id):
        when = f" [when {edge.when}]" if edge.when else ""
        layer = _edge_layer(loaded, repository, workflow, edge)
        print(f"{edge.id}: {edge.from_} -> {edge.to}{when} order {edge.order} ({layer})", file=out)
    for id, node in sorted(scheme.nodes.items()):
        shown = " ".join(f"{f.name}={getattr(node, f.name)}" for f in fields(Node)
                         if f.name not in ("id", "kind") and getattr(node, f.name) not in ("", (), {}, frozenset(), None, False))
        print(f"node {id} kind={node.kind}" + (f" {shown}" if shown else ""), file=out)
    for one in sorted(scheme.interrupts, key=lambda i: i.id):
        when = f" [when {one.when}]" if one.when else ""
        layer = _layer(loaded, repository, f"workflows|{workflow}|interrupts|{one.id}") or SHIPPED
        print(f"interrupt {one.id}: {one.phase}{when} -> {one.to} order {one.order} ({layer})", file=out)
    return 0
