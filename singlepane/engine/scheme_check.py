"""The scheme check (spec §9): the graph part (ends, reachability, defaults, cycles, limits) and the semantic part
(expressions, registries, branch rules). Pure."""
import importlib
from dataclasses import dataclass

from . import cel
from . import journal_facts  # noqa: F401  (registers the journal facts)
from .fact_registry import FACTS
from .replay import ROLE_SETTING, role_of
from .vocabulary import OWNER as NO_ROLE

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
        has_limit = node.max_visits is not None or (node.role and (_unresolved(node, live) or live.rounds(role_of(node, live)) is not None))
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


COMMAND_RESULTS = ("ok", "failed", "timeout")
COMMAND_WORDS = ("folder", "branch", "head", "ref")      # the `{word}`s of a command's `run`, beside `{file:PATH}` and `{env:NAME}`


def _actions():
    from .run import ACTIONS      # run imports settings, which imports this module's callers
    return ACTIONS


def _conditions(scheme):
    """Every condition of the scheme as (path, key, text, the edge's `from` node or None)."""
    top = f"workflows.{scheme.name}"
    found = [(top, "starts_when", scheme.starts_when, None)]
    for e in scheme.edges:
        found.append((f"{top}.edges.{e.id}", "when", e.when, e.from_))
    for i in scheme.interrupts:
        found.append((f"{top}.interrupts.{i.id}", "when", i.when, None))
    for id, n in scheme.nodes.items():
        found += [(f"{top}.nodes.{id}", key, getattr(n, key), None) for key in ("until", "done_when")]
    return [c for c in found if c[2]]


def _parsed(text):
    try:
        return cel.parse(text)
    except cel.CelError:
        return None


def _do(node):
    return node.do or node.id


def _domain(scheme, live, node):
    """The results an edge guard may name for the node it leaves, empty when the node has no closed domain."""
    if node is None:
        return ()
    if node.kind == "role":
        return tuple(live.verdicts(role_of(node, live)) or ())
    if node.kind == "action":
        found = _actions().get(_do(node))
        return tuple(sorted(found.results)) if found else ()
    if node.kind == "command":
        return COMMAND_RESULTS
    if node.kind == "ask":
        return tuple(node.options)
    return ()


class _Scope:
    """The scope of one condition for `cel.check`: the registry's facts, the journal facts with their argument kinds, and in an edge
    guard `result` (typed by the domain of the node the edge leaves) and `data.<k>`."""

    def __init__(self, scheme, live, edge_from=None):
        self.scheme, self.live, self.edge_from = scheme, live, edge_from
        self.in_edge = edge_from is not None
        self.domain = _domain(scheme, live, scheme.nodes.get(edge_from)) if self.in_edge else ()

    def name(self, parts):
        head = parts[0]
        if self.in_edge and head == "result" and len(parts) == 1:
            return cel.Sig("string", enum=self.domain)
        if self.in_edge and head == "data" and len(parts) == 2:
            return cel.Sig("any")
        found = FACTS.get(head)
        if found is None or len(parts) != 1:
            return None
        if found.kind == "live":
            return None if found.args else cel.Sig(found.type, found.nullable, found.enum)      # a live fact with args is only called
        if not found.args or (head == "passed" and self.in_edge):
            return cel.Sig(found.type)
        return None

    def call(self, name, args):
        found = FACTS.get(name)
        if found is None or (found.kind != "journal" and not (found.kind == "live" and found.args)):
            return None
        if name == "passed" and not args and self.in_edge:
            return cel.Sig("bool")
        if len(args) != len(found.args):
            raise cel.CelError(f"{name} takes {len(found.args)} argument(s), got {len(args)}", getattr(args[0], "at", 0) if args else 0)
        for kind, arg in zip(found.args, args):
            if not (isinstance(arg, cel.Lit) and isinstance(arg.value, str)):
                raise cel.CelError(f"{name}: a {kind} argument is a string literal", arg.at)
            self.argument(name, kind, arg)
        if name == "setting" and isinstance(self.live.setting(args[0].value), bool):
            return cel.Sig("bool")      # the value is read as it is: a boolean setting is no string
        if name == "setting" and isinstance(self.live.setting(args[0].value), (list, tuple)):
            return cel.Sig("list<string>")      # a list setting is one: `data('node', 'key') in setting('...')`
        # a call cannot be guarded by `!= null`, so its result is checked as the plain type
        return cel.Sig(found.type, enum=found.enum)

    def argument(self, name, kind, arg):
        value = arg.value
        if kind == "node" and value not in self.scheme.nodes:
            raise cel.CelError(f"{name}: {value!r} names no node", arg.at)
        if kind == "interrupt" and value not in {i.id for i in self.scheme.interrupts}:
            raise cel.CelError(f"{name}: {value!r} names no interrupt", arg.at)
        if kind == "setting":
            from . import settings_view
            if not self.live.setting_known(value):
                raise cel.CelError(f"{name}: {value!r} is not a known setting", arg.at)
            if settings_view.secret(value, None):
                raise cel.CelError(f"{name}: {value!r} is a secret and no condition reads it", arg.at)


def _tags():
    try:
        return importlib.import_module(f"{__package__}.tags").TAGS
    except (ImportError, AttributeError):
        return None


def _named(expr):
    """(called function names, first parts of names) of a parsed condition."""
    calls, names = set(), set()
    for e in _walk(expr):
        if isinstance(e, cel.Call):
            calls.add(e.name)
        elif isinstance(e, cel.Name):
            names.add(e.parts[0])
    return calls, names


def _used(scheme):
    """[(path, key, fact)] for every registered fact a condition names."""
    found = []
    for path, key, text, _ in _conditions(scheme):
        expr = _parsed(text)
        if expr is not None:
            found += [(path, key, FACTS[n]) for n in sorted(set().union(*_named(expr))) if n in FACTS]
    return found


def facts_used(scheme):
    """The registered facts the conditions name; kept on the scheme (it does not change): a list builds a flow for each row."""
    found = scheme.__dict__.get("_facts_used")
    if found is None:
        found = {fact.name: fact for _, _, fact in _used(scheme)}
        object.__setattr__(scheme, "_facts_used", found)
    return found


def _host_methods(scheme):
    """[(path, key, method)]: the host methods of the action nodes and of the live facts the conditions name."""
    top = f"workflows.{scheme.name}"
    found = []
    for id in sorted(scheme.nodes):
        node = scheme.nodes[id]
        action = _actions().get(_do(node)) if node.kind == "action" else None
        found += [(f"{top}.nodes.{id}", "do", m) for m in (action.needs_host if action else ())]
    for path, key, fact in _used(scheme):
        if fact.kind == "live":
            found += [(path, key, p[len("host."):]) for p in fact.ports if p.startswith("host.")]
    return found


def needs_host(scheme):
    return tuple(sorted({m for _, _, m in _host_methods(scheme)}))


def _covers(expr, option):
    """Whether a guard names `result == '<option>'` (or `result in [..., '<option>', ...]`)."""
    for e in _walk(expr):
        if isinstance(e, cel.Cmp) and isinstance(e.left, cel.Name) and e.left.parts == ("result",):
            if e.op == "==" and isinstance(e.right, cel.Lit) and e.right.value == option:
                return True
            if e.op == "in" and isinstance(e.right, cel.ListLit) and any(i.value == option for i in e.right.items):
                return True
    return False


def _dominated(scheme, ask, target):
    """Whether every path from start to `target` passes `ask`: without the ask the target is unreachable."""
    out = {id: ([] if id == ask else ts) for id, ts in _successors(scheme).items()}
    return target not in _reach([scheme.start], out)


def _branches(scheme, live, err):
    top = f"workflows.{scheme.name}"
    nodes, actions = scheme.nodes, _actions()
    out = _successors(scheme)
    for id in sorted(nodes):
        node = nodes[id]
        if node.kind == "join" and getattr(nodes.get(node.join_of), "kind", "") != "fork":
            err(f"{top}.nodes.{id}", "join_of", f"{id} joins {node.join_of!r}, which is no fork")
    member = {}
    for fid in sorted(nodes):
        if nodes[fid].kind != "fork":
            continue
        path = f"{top}.nodes.{fid}"
        joins = [id for id in sorted(nodes) if nodes[id].kind == "join" and nodes[id].join_of == fid]
        if len(joins) != 1:
            err(path, "join", f"the fork {fid} needs exactly one join, found {len(joins)}")
            continue
        j = joins[0]
        branches = []
        for e in sorted((e for e in scheme.edges if e.from_ == fid), key=lambda e: e.id):
            if e.to == j or e.to not in nodes:
                continue
            seen, stack = set(), [e.to]
            while stack:
                n = stack.pop()
                if n in seen or n == j or n not in nodes:
                    continue
                seen.add(n)
                stack.extend(out[n])
            branches.append((e.to, seen))
        for entry, b in branches:
            into = {n: [x for x in scheme.edges if x.to == n] for n in b}
            for n, edges in into.items():
                for x in edges:
                    if x.from_ not in b and not (x.from_ == fid and n == entry):
                        err(f"{top}.edges.{x.id}", "to", f"an edge enters the branch of {fid} at {n} from outside it")
            reaches, stack = set(), [n for n in b if j in out[n]]
            while stack:
                n = stack.pop()
                if n not in reaches:
                    reaches.add(n)
                    stack.extend(x.from_ for x in scheme.edges if x.to == n and x.from_ in b)
            for x in sorted(scheme.edges, key=lambda x: x.id):
                if x.from_ in b and (x.to == OWNER or (x.to in b and x.to not in reaches)):
                    err(f"{top}.edges.{x.id}", "to", f"an edge leaves the branch of {fid} to {x.to} instead of its join {j}")
            exits = [x for x in scheme.edges if x.from_ in b and x.to == j]
            if len(exits) != 1:
                err(path, "edges", f"the branch of {fid} through {entry} has {len(exits)} exits to {j}, it needs one")
            for n in b:
                member.setdefault(n, set()).add(fid + "/" + entry)
        writers = []
        for n in sorted({n for _, b in branches for n in b}):
            node = nodes[n]
            action = actions.get(_do(node)) if node.kind == "action" else None
            if (node.kind == "role" and live.writes_code(role_of(node, live))) or (action and action.kind == "git"):
                writers.append(n)
        if len(writers) > 1:
            err(path, "writes", f"more than one node of the fork {fid} writes the worktree: {', '.join(writers)}")
    for n in sorted(member):
        if len(member[n]) > 1:
            err(f"{top}.nodes.{n}", "id", f"{n} belongs to more than one branch")


def _command_words(node, path, err):
    from .settings_view import REFERENCE      # settings_view imports settings, which imports this module's callers
    if not node.run:
        err(path, "run", f"the command {node.id} has nothing to run")
    for name in (m[1] for word in node.run for m in REFERENCE.finditer(word)):
        kind, _, argument = name.partition(":")
        if kind == "env" and argument not in node.env:
            err(path, "run", f"the command {node.id}: {{{name}}} names a variable its env does not list")
        elif not argument and name not in COMMAND_WORDS:
            err(path, "run", f"the command {node.id}: unknown word {{{name}}}")


def _unresolved(node, live):
    """Whether the role of the node is a setting's value and the check is of no repository: the role is known only per repository."""
    return bool(ROLE_SETTING.fullmatch(node.role)) and hasattr(live, "repository") and not live.repository


def _named_results(scheme, node):
    """The results the routes of a node need its role to return: its `passes` and every `result == '<x>'` a guard of its edges names."""
    found = set(node.passes or ())
    for e in scheme.edges:
        expr = _parsed(e.when) if e.from_ == node.id and e.when else None
        for sub in _walk(expr) if expr is not None else ():
            if isinstance(sub, cel.Cmp) and isinstance(sub.left, cel.Name) and sub.left.parts == ("result",):
                if sub.op == "==" and isinstance(sub.right, cel.Lit) and isinstance(sub.right.value, str):
                    found.add(sub.right.value)
                elif sub.op == "in" and isinstance(sub.right, cel.ListLit):
                    found |= {i.value for i in sub.right.items if isinstance(i.value, str)}
    return sorted(found)


def _check_role(scheme, live, node, path, err):
    if _unresolved(node, live):
        return
    role = role_of(node, live)
    if role == NO_ROLE and ROLE_SETTING.fullmatch(node.role):
        return      # the setting says the owner answers: no role runs this node
    verdicts = live.verdicts(role) if role else ()
    if not ROLE_SETTING.fullmatch(node.role):
        if not verdicts:
            err(path, "role", f"role {node.role!r} has no verdicts")
        return
    key = ROLE_SETTING.fullmatch(node.role)[1]
    if not verdicts:
        err(path, "role", f"the setting {key} names {role!r}, a role with no verdicts")
        return
    missing = [v for v in _named_results(scheme, node) if v not in verdicts]
    if missing:
        err(path, "role", f"the setting {key} names the role {role!r}, which lacks the verdicts the routes of {node.id} need: {', '.join(missing)}")


def check_semantic(scheme, live, host_supports=None):
    top = f"workflows.{scheme.name}"
    nodes, problems = scheme.nodes, []

    def err(path, key, message, level="error"):
        problems.append(Problem(level, path, key, message))

    for path, key, text, edge_from in _conditions(scheme):
        expr = _parsed(text)
        if expr is None:
            continue        # parse already refused it at load
        try:
            cel.check(expr, _Scope(scheme, live, edge_from))
        except cel.CelError as error:
            err(path, key, error.message)

    known_tags = _tags()
    actions = _actions()
    for id in sorted(nodes):
        node, path = nodes[id], f"{top}.nodes.{id}"
        if node.kind == "role":
            _check_role(scheme, live, node, path, err)
        if node.kind == "action" and _do(node) not in actions:
            err(path, "do", f"no action {_do(node)!r}")
        if node.kind == "command" and node.repeat != "safe" and not node.done_when:
            err(path, "repeat", f"the command {id} needs repeat = \"safe\" or a done_when")
        if node.kind == "command":
            _command_words(node, path, err)
        if node.kind == "ask":
            mine = [e for e in scheme.edges if e.from_ == id]
            if not any(not e.when for e in mine):
                guards = [_parsed(e.when) for e in mine]
                for option in node.options:
                    if not any(g is not None and _covers(g, option) for g in guards):
                        err(path, "options", f"the option {option!r} of {id} has no edge on result == {option!r} and there is no default")
        if node.on_limit in nodes and nodes[node.on_limit].kind == "ask":
            ask = nodes[node.on_limit]
            ends = any(e.from_ == ask.id and nodes.get(e.to) is not None and nodes[e.to].kind == "end" for e in scheme.edges)
            if "stop" not in ask.options and not ends:
                err(path, "on_limit", f"the ask {ask.id} lists no stop and has no edge to an end")
        if node.kind == "action" and _do(node) in actions:
            ask = actions[_do(node)].approved_by
            if ask in nodes and not _dominated(scheme, ask, id):
                err(path, "approved_by", f"{id} is reachable from start without passing the ask {ask!r} that approves it")
        for fact in node.per:
            found = FACTS.get(fact)
            if found is None or found.per is None:
                err(path, "per", f"{fact!r} is no fact with a per kind")
        if known_tags is not None:
            for tag in sorted(node.tags):
                if tag not in known_tags:
                    err(path, "tags", f"unknown tag {tag!r}", "warning")
    if scheme.again_when and (FACTS.get(scheme.again_when) is None or FACTS[scheme.again_when].per is None):
        err(top, "again_when", f"{scheme.again_when!r} is no fact with a per kind")

    seen, queue = {scheme.start}, [scheme.start]
    while queue:
        id = queue.pop(0)
        if id not in nodes:
            continue
        if "threads" in nodes[id].per:
            if nodes[id].kind != "role":
                err(f"{top}.nodes.{id}", "per", f"{id} is the first node under per threads and takes the snapshot, it must be a role")
            break
        for e in scheme.edges_from(id):
            if e.to not in seen:
                seen.add(e.to)
                queue.append(e.to)

    _branches(scheme, live, err)

    if host_supports is not None:
        for path, key, method in _host_methods(scheme):
            if method not in host_supports:
                err(path, key, f"{path.rsplit('.', 1)[-1]} needs the host method {method}, which this host does not support")
    return problems


def check(scheme, live, host_supports=None):
    return check_graph(scheme, live) + check_semantic(scheme, live, host_supports)
