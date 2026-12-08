"""The scheme model: the graph part of a workflow (nodes, edges, interrupts) parsed from its settings table,
the shorthand expanded, plus its canonical form and digest. Pure."""
import hashlib
import json
from dataclasses import dataclass, field, fields

from . import cel

KINDS = ("role", "command", "action", "ask", "wait", "xor", "fork", "join", "end")
VIRTUAL = ("wait", "xor")
NO_NEXT = ("end", "fork", "join")
PHASES = ("first", "before", "after")
TOP_KEYS = ("start", "on_end", "again_when", "starts_when", "nodes", "edges", "interrupts")
STRINGS = ("role", "do", "text", "recommended", "shows", "auto_yes", "why", "why_from", "legacy", "reason",
           "next", "on_limit", "until", "done_when")
LISTS = ("run", "env", "options", "resets", "passes", "per", "tags")
INTS = ("timeout", "max_visits")
NODE_KEYS = ("kind", "args", "repeat", "approves", "interruptible", "join", "disabled") + STRINGS + LISTS + INTS
EDGE_KEYS = ("from", "to", "when", "via", "limit_of", "order", "return", "disabled")
INTERRUPT_KEYS = ("phase", "when", "to", "via", "after_abort", "order", "return", "reset_on", "disabled")
RESET_KEYS = ("node", "result", "clean")


class SchemeError(ValueError):
    def __init__(self, message, path, key):
        super().__init__(f"{path}: {key}: {message}")
        self.message, self.path, self.key = message, path, key


@dataclass(frozen=True)
class Node:
    id: str
    kind: str
    role: str = ""
    do: str = ""
    args: dict = field(default_factory=dict)
    run: tuple = ()
    env: tuple = ()
    timeout: int | None = None
    repeat: str = ""
    done_when: str = ""
    text: str = ""
    options: tuple = ()
    recommended: str = ""
    auto_yes: str = ""
    approves: str = "head"
    shows: str = ""
    resets: tuple = ()
    until: str = ""
    why: str = ""
    why_from: str = ""
    interruptible: bool = False
    join_of: str = ""
    passes: tuple | None = None
    per: tuple = ()
    tags: frozenset = frozenset()
    max_visits: int | None = None
    on_limit: str = ""
    legacy: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Edge:
    id: str
    from_: str
    to: str
    when: str = ""
    order: int = 0
    return_: bool = False
    via: str = ""
    limit_of: str = ""


@dataclass(frozen=True)
class ResetOn:
    node: str
    result: str
    clean: bool = True


@dataclass(frozen=True)
class Interrupt:
    id: str
    phase: str
    when: str
    to: str
    order: int = 0
    return_: bool = False
    via: str = ""
    after_abort: str = ""
    reset_on: ResetOn | None = None


@dataclass(frozen=True)
class Scheme:
    name: str
    start: str
    nodes: dict
    edges: tuple
    interrupts: tuple
    on_end: str = ""
    again_when: str = ""
    starts_when: str = ""

    def node(self, id):
        return self.nodes[id]

    def edges_from(self, id):
        mine = [e for e in self.edges if e.from_ == id]
        guarded = sorted((e for e in mine if e.when), key=lambda e: (e.order, e.id))
        return guarded + [e for e in mine if not e.when]


def _check(value, kind, path, key):
    ok = {"str": isinstance(value, str), "bool": isinstance(value, bool),
          "int": isinstance(value, int) and not isinstance(value, bool),
          "list": isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value),
          "table": isinstance(value, dict)}[kind]
    if not ok:
        raise SchemeError(f"expected {kind}", path, key)
    return value


def _unknown(table, allowed, path):
    for key in table:
        if key not in allowed:
            raise SchemeError("unknown key", path, key)


def _cond(text, path, key):
    try:
        cel.parse(text)
    except cel.CelError as e:
        raise SchemeError(e.message, path, key) from e


def _ident(id, where, name):
    if not id or "." in id:
        raise SchemeError("an id is not empty and has no '.'", f"workflows.{name}.{where}.{id}", "id")


def _node(id, raw, name):
    path = f"workflows.{name}.nodes.{id}"
    _check(raw, "table", path, "id")
    _unknown(raw, NODE_KEYS, path)
    kind = raw.get("kind", "")
    if kind == "or":
        raise SchemeError("kind 'or' (inclusive OR) is deferred, spec §7", path, "kind")
    if kind not in KINDS:
        raise SchemeError(f"kind is one of {', '.join(KINDS)}", path, "kind")
    kw = {}
    for key in STRINGS:
        if key in raw:
            kw[key] = _check(raw[key], "str", path, key)
    for key in LISTS:
        if key in raw:
            v = tuple(_check(raw[key], "list", path, key))
            kw[key] = frozenset(v) if key == "tags" else v
    for key in INTS:
        if key in raw:
            if _check(raw[key], "int", path, key) < 1:
                raise SchemeError("must be at least 1", path, key)
            kw[key] = raw[key]
    for key in ("repeat", "approves"):
        if key in raw:
            _check(raw[key], "str", path, key)
            kw[key] = raw[key]
    if "repeat" in raw and raw["repeat"] not in ("safe",):
        raise SchemeError("repeat is 'safe'", path, "repeat")
    if "approves" in raw and raw["approves"] not in ("head", "target"):
        raise SchemeError("approves is 'head' or 'target'", path, "approves")
    if "interruptible" in raw:
        kw["interruptible"] = _check(raw["interruptible"], "bool", path, "interruptible")
    if "args" in raw:
        kw["args"] = _check(raw["args"], "table", path, "args")
    if "join" in raw:
        j = _check(raw["join"], "table", path, "join")
        _unknown(j, ("of",), path + ".join")
        kw["join_of"] = _check(j.get("of", ""), "str", path, "join.of")
    kw.pop("next", None)
    for key in ("until", "done_when"):
        if kw.get(key):
            _cond(kw[key], path, key)
    return Node(id, kind, **kw)


def _edge(id, raw, name):
    path = f"workflows.{name}.edges.{id}"
    _check(raw, "table", path, "id")
    _unknown(raw, EDGE_KEYS, path)
    kw = {}
    for key in ("to", "when", "via", "limit_of"):
        if key in raw:
            kw[key] = _check(raw[key], "str", path, key)
    if "from" in raw:
        kw["from_"] = _check(raw["from"], "str", path, "from")
    if "order" in raw:
        kw["order"] = _check(raw["order"], "int", path, "order")
    if "return" in raw:
        kw["return_"] = _check(raw["return"], "bool", path, "return")
    for key in ("from_", "to"):
        if not kw.get(key):
            raise SchemeError("required", path, "from" if key == "from_" else key)
    if kw.get("when"):
        _cond(kw["when"], path, "when")
    return Edge(id, **kw)


def _interrupt(id, raw, name):
    path = f"workflows.{name}.interrupts.{id}"
    _check(raw, "table", path, "id")
    _unknown(raw, INTERRUPT_KEYS, path)
    kw = {}
    for key in ("phase", "when", "to", "via", "after_abort"):
        if key in raw:
            kw[key] = _check(raw[key], "str", path, key)
    if kw.get("phase") not in PHASES:
        raise SchemeError(f"phase is one of {', '.join(PHASES)}", path, "phase")
    for key in ("when", "to"):
        if not kw.get(key):
            raise SchemeError("required", path, key)
    _cond(kw["when"], path, "when")
    if "order" in raw:
        kw["order"] = _check(raw["order"], "int", path, "order")
    if "return" in raw:
        kw["return_"] = _check(raw["return"], "bool", path, "return")
    if "reset_on" in raw:
        r = _check(raw["reset_on"], "table", path, "reset_on")
        _unknown(r, RESET_KEYS, path + ".reset_on")
        for key in ("node", "result"):
            _check(r.get(key, ""), "str", path, f"reset_on.{key}")
        if "clean" in r:
            _check(r["clean"], "bool", path, "reset_on.clean")
        kw["reset_on"] = ResetOn(r.get("node", ""), r.get("result", ""), r.get("clean", True))
    return Interrupt(id, **kw)


def _live(raw):
    return not (isinstance(raw, dict) and raw.get("disabled") is True)


def parse(name, table):
    top = f"workflows.{name}"
    _check(table, "table", top, "nodes")
    _unknown(table, TOP_KEYS, top)
    kw = {}
    for key in ("start", "on_end", "again_when", "starts_when"):
        kw[key] = _check(table.get(key, ""), "str", top, key)
    if not kw["start"]:
        raise SchemeError("required", top, "start")
    if kw["starts_when"]:
        _cond(kw["starts_when"], top, "starts_when")
    raw_nodes = _check(table.get("nodes", {}), "table", top, "nodes")
    raw_edges = _check(table.get("edges", {}), "table", top, "edges")
    raw_ints = _check(table.get("interrupts", {}), "table", top, "interrupts")
    for id in raw_nodes:
        _ident(id, "nodes", name)
    for id in raw_edges:
        _ident(id, "edges", name)
    for id in raw_ints:
        _ident(id, "interrupts", name)
    nodes = {id: _node(id, raw_nodes[id], name) for id in sorted(raw_nodes) if _live(raw_nodes[id])}
    edges = {id: _edge(id, raw_edges[id], name) for id in sorted(raw_edges) if _live(raw_edges[id])}
    interrupts = tuple(_interrupt(id, raw_ints[id], name) for id in sorted(raw_ints) if _live(raw_ints[id]))
    if kw["start"] not in nodes:
        raise SchemeError("names no node", top, "start")
    for id, node in nodes.items():
        target = raw_nodes[id].get("next")
        if target is None:
            continue
        path = f"{top}.nodes.{id}"
        _check(target, "str", path, "next")
        if node.kind in NO_NEXT:
            raise SchemeError(f"a {node.kind} node has no next", path, "next")
        if node.kind in VIRTUAL:
            edges[f"{id}: next"] = Edge(f"{id}: next", id, target)
        elif node.passes is not None or node.role:
            edges[f"{id}: next"] = Edge(f"{id}: next", id, target, "passed()", 1000)
            if not any(e.from_ == id and not e.when for e in edges.values()):
                edges[f"{id}: else"] = Edge(f"{id}: else", id, "@owner", "", 1001)
        else:
            raise SchemeError("next needs passes, a role or a wait or xor node", path, "next")
    for id in nodes:
        defaults = [e.id for e in edges.values() if e.from_ == id and not e.when]
        if len(defaults) > 1 and nodes[id].kind != "fork":       # a fork takes every edge: one token each
            raise SchemeError(f"more than one edge without when from {id}: {', '.join(sorted(defaults))}",
                              f"{top}.edges.{sorted(defaults)[1]}", "when")
    return Scheme(name, nodes=nodes, edges=tuple(edges[id] for id in sorted(edges)), interrupts=interrupts, **kw)


def _plain(obj, skip=("id",)):
    out = {}
    for f in fields(obj):
        if f.name in skip:
            continue
        v = getattr(obj, f.name)
        if isinstance(v, frozenset):
            v = sorted(v)
        elif isinstance(v, tuple):
            v = list(v)
        elif isinstance(v, ResetOn):
            v = _plain(v, ())
        out[f.name] = v
    return out


def body(scheme):
    return {
        "start": scheme.start, "on_end": scheme.on_end, "again_when": scheme.again_when,
        "starts_when": scheme.starts_when,
        "nodes": {id: _plain(n) for id, n in sorted(scheme.nodes.items())},
        "edges": {e.id: _plain(e) for e in sorted(scheme.edges, key=lambda e: e.id)},
        "interrupts": {i.id: _plain(i) for i in sorted(scheme.interrupts, key=lambda i: i.id)},
    }


def canonical(scheme):
    return json.dumps(body(scheme), sort_keys=True, separators=(",", ":"))


def digest(scheme):
    return hashlib.sha256(canonical(scheme).encode()).hexdigest()[:16]


def from_body(name, b):
    def node(id, v):
        v = dict(v)
        v["tags"] = frozenset(v.get("tags", ()))
        for key in LISTS[:-1]:
            if v.get(key) is not None:
                v[key] = tuple(v[key])
        return Node(id, **v)

    def interrupt(id, v):
        v = dict(v)
        if v.get("reset_on") is not None:
            v["reset_on"] = ResetOn(**v["reset_on"])
        return Interrupt(id, **v)

    return Scheme(
        name, b["start"], {id: node(id, v) for id, v in b["nodes"].items()},
        tuple(Edge(id, **v) for id, v in b["edges"].items()),
        tuple(interrupt(id, v) for id, v in b["interrupts"].items()),
        b["on_end"], b["again_when"], b["starts_when"])
