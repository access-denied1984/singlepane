"""Schemes for tests: a linear chain built from step names (`linear`) and the smallest valid scheme workflow as TOML text (`minimal`)."""
import json
from dataclasses import replace

from singlepane.engine import run
from singlepane.engine.scheme import Scheme, parse

# step names the registry holds under another action: the node `do`es the action with these args
DOES = {"take task": ("set status", {"status": "taken"}), "task status: done": ("set status", {"status": "done"})}
ASKS = ("owner yes on review", "owner yes on push", "inbox entry", "owner yes on reply", "owner yes on resolve", "owner yes on push target",
        "owner yes on merge")      # the step names a chain makes ask nodes
TAGS = {"branch": ("target_journal",), "push": ("publishes", "head_made"), "review checkout": ("head_made",), "merge": ("delivers", "final"),
        "merge locally": ("delivers", "final"), "worker": ("pr_summary",), "checks": ("pr_checks",), "reviewer": ("pr_review",), "take task": ("takes",),
        "close task": ("closes",), "close tasks": ("closes",), "setup": ("retries",)}      # the tags a chain gives the node of such a name
PASSES = {"worker": ("done",)}
OWNER_ASK = ("yes",)


def _node(name, passes, per):
    if name in DOES:
        do, args = DOES[name]
        node = {"kind": "action", "do": do, "args": args}
    elif name in run.ACTIONS:
        node = {"kind": "action", "do": name}
    elif name in ASKS:
        node = {"kind": "ask"}
    else:
        node = {"kind": "role", "role": name}
    node["passes"] = list(passes.get(name) or PASSES.get(name) or (OWNER_ASK if node["kind"] == "ask" else ("ok",)))
    if TAGS.get(name):
        node["tags"] = sorted(TAGS[name])
    if per.get(name):
        node["per"] = list(per[name])
    return node


def linear(name, steps, passes=None, on=None, per=None, again_when="", starts_when="") -> Scheme:
    """The chain `start -> steps...` by `next`, ending `done`; the routes of `on` (`"step: result": target`) are guarded edges, `per` (fact ->
    steps) is set on the listed nodes. A step the registry holds as an action is an action node, an ask an ask node, any other a role.
    Nodes `done` and `stopped` end the run; a route may name them."""
    passes, on, per = passes or {}, on or {}, per or {}
    steps = list(steps)
    owned = {s: tuple(f for f, listed in per.items() if s in listed) for s in steps}
    nodes = {s: _node(s, passes, {s: owned[s]}) for s in steps}
    for before, after in zip(steps, steps[1:] + ["done"]):
        nodes[before]["next"] = after
    nodes["done"] = {"kind": "end", "reason": "done"}
    nodes["stopped"] = {"kind": "end"}
    edges = {}
    for n, (key, target) in enumerate(sorted(on.items()), 1):
        step, _, result = key.partition(": ")
        edges[key] = {"from": step, "to": target, "when": f"result == '{result}'", "order": n}
        if step in steps and target in steps and steps.index(target) <= steps.index(step):
            edges[key]["return"] = True                 # back along the chain: counted against the node's visits
            limit = f"{target}: round limit"
            nodes[target]["on_limit"] = limit
            if nodes[target]["kind"] != "role":
                nodes[target].setdefault("max_visits", 3)
            nodes[limit] = {"kind": "ask", "options": ["one more round", "stop"]}
            edges[f"{limit}: one more round"] = {"from": limit, "to": target, "when": "result == 'one more round'", "order": 1}
            edges[f"{limit}: owner"] = {"from": limit, "to": "@owner"}
            edges[f"{limit}: stop"] = {"from": limit, "to": "stopped", "when": "result == 'stop'", "order": 2}
        if nodes[step]["kind"] == "ask":
            options = nodes[step].setdefault("options", [*nodes[step]["passes"]])
            options += [result] if result not in options else []
    # `stopped` is entered by the owner's stop, which no condition names: an interrupt that never holds keeps the node reachable
    interrupts = {"stop": {"phase": "first", "when": "false", "to": "stopped"}}
    if "merge base" in steps:           # the base moved on after the merge: the merge is done again
        interrupts["redo"] = {"phase": "before", "when": "base_ahead > 0 && visits('merge base') > 0", "to": "merge base",
                              "return": True, "via": "redo", "order": 4}
    table = {"start": steps[0], "on_end": "cleanup", "nodes": nodes, "edges": edges, "interrupts": interrupts}
    if again_when:
        table["again_when"] = again_when
    if starts_when:
        table["starts_when"] = starts_when
    return parse(name, table)


def cut(shipped, steps, gates=(), nodes=(), edges=(), interrupts=(), **more) -> Scheme:
    """The chain `linear` makes of `steps` (`more` are its other arguments) with parts of the `shipped` scheme taken by id: its `gates` (waits
    before a step, which the chain then runs through), other `nodes`, `edges` and `interrupts` (one of the chain's own with the same id is replaced). What the shipped scheme decides about them stays its own."""
    chain = linear(shipped.name, steps, **more)
    kept = {id: shipped.nodes[id] for id in (*gates, *nodes)}
    gated = {shipped.edges_from(gate)[0].to: gate for gate in gates}
    moved = tuple(replace(edge, to=gated[edge.to]) if edge.to in gated and not edge.return_ else edge for edge in chain.edges)
    taken = tuple(edge for edge in shipped.edges if edge.id in edges or edge.from_ in (*gates, *nodes))
    return replace(chain, nodes={**chain.nodes, **kept}, edges=moved + taken,
                   interrupts=tuple(i for i in chain.interrupts if i.id not in interrupts) + tuple(i for i in shipped.interrupts if i.id in interrupts))


MINIMAL = {"works_on": "task", "start": "done", "on_end": ""}


def minimal(name, **overrides) -> str:
    """The TOML text of the smallest valid scheme workflow `name`: one `end` node. `overrides` are leaf values of the workflow table
    (`works_on`, `start`, ...); a value that is a list or str is written as TOML."""
    leaves = {**MINIMAL, **overrides}
    lines = [f'[workflows."{name}"]']
    for key, value in leaves.items():
        if value != "" or key in overrides:
            lines.append(f"{key} = {json.dumps(value)}")
    lines += [f'[workflows."{name}".nodes.done]', 'kind = "end"', 'reason = "done"']
    return "\n".join(lines) + "\n"
