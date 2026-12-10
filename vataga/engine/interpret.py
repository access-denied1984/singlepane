"""The interpreter of a scheme: the next decision from the scheme, the facts, the journal and the live settings alone.

`decide` replays the round onto the scheme, finds the position of the token (the start node, the node after the last visit, or the
first visit a `per` fact made stale), and follows the edges from there to the first node that needs something: a step to run,
a wait that holds, a question for the owner or the end. Nothing is stored: the same inputs give the same decisions.

A *question* is a result the scheme routes nowhere (`@owner` after a result that is not `failed`), an `ask` node without `passes`
and an `asked` entry of the daemon or the guard: it stays whatever the facts do. A *gate* is an `ask` with `passes` or an `@owner`
after a `failed` result: it is stale with the `per` facts of its node like any visit.

An *interrupt* is a scheme-level rule by phase: `first` before any stop or question, `before` after a question and before the chain,
`after` the chain unless it ended at a holding wait (a `wait` that is not `interruptible` and whose `until` is false), a question
or the end. The first true one by `(order, id)` wins; with `return` it is a `Step(to, via=<its via, else its id>)`, an excursion counted under that name, else `to` is entered as a node.
A *return edge* leads to a node on the path; when the node it counts (`limit_of`, else its `from`) has used its `max_visits`
(a role node's `rounds` by default), the chain takes that node's `on_limit` instead.
"""
from dataclasses import replace

from . import cel, journal_facts  # noqa: F401  (registers the journal facts)
from .agent import FAILED
from .decisions import Ask, End, Step, Wait
from .entries import closing_token, token_of
from .fact_registry import fact
from .per import PER, entry_value
from .replay import Live, replay, role_of  # noqa: F401  (Live is re-exported)
from .rounds import NOTHING, begun, last_ended, restart_cut, stopping_of
from .vocabulary import HELD

OWNER = "@owner"
RUNS = ("role", "action", "command")


class Env:
    """The scope of a condition (`cel.Env`): live facts from the facts, journal facts from the replay; `result` and `data` are the
    latest entry of `node` (the `from` node of the edge), `passed()` without an argument is `node`, `waiting` the chain's holding state."""

    def __init__(self, facts, replay_=None, node="", waiting=False):
        self.facts, self.replay, self.node, self.waiting = facts, replay_, node, waiting

    def _latest(self):
        return (self.replay.latest(self.node) if self.replay and self.node else None) or {}

    def name(self, parts):
        head = parts[0]
        if head == "result" and len(parts) == 1:
            return self._latest().get("result") or ""
        if head == "data":
            return ((self._latest().get("data") or {}).get(parts[1])) if len(parts) == 2 else None
        if head == "waiting" and len(parts) == 1:
            return self.waiting
        found = fact(head)
        if found is None or len(parts) != 1:
            return None
        if found.kind == "live":
            return None if found.args else found.read(self.facts)
        return self.call(head, ())

    def call(self, name, args):
        found = fact(name)
        if found is not None and found.kind == "live" and found.args:
            return found.read(self.facts, *args) if len(args) == len(found.args) else None
        if found is None or found.kind != "journal" or self.replay is None:
            return None
        if name == "waiting":
            return self.waiting
        if name == "passed" and not args:
            args = (self.node,)
        try:
            return found.read(self.replay, *args, facts=self.facts) if found.with_facts else found.read(self.replay, *args)
        except (KeyError, TypeError):
            return None


def _true(text, env):
    return cel.evaluate(cel.parse(text), env) is True


def condition(scheme, text, facts, journal, live):
    """Whether the condition `text` of `scheme` that no edge holds (a node's `done_when`) is true now, on the round of `journal`."""
    entries, _ = current_round(scheme, facts, journal)
    return _true(text, Env(facts, replay(scheme, entries, live)))


def current_round(scheme, facts, journal):
    """`(the entries of the round now, the End when no round is to start)`: after an `ended` a scheme with `again_when` starts a new
    round only when that fact is not the value the last round worked on; `starts_when` gates the start of a round only."""
    journal = [x for x in journal if isinstance(x, dict)]      # a torn entry is no entry
    journal = journal[restart_cut(journal):]      # the owner's restart of a stopped task: the rounds before it are history
    last = last_ended(journal)
    ended = journal[last] if last >= 0 and scheme.again_when else None
    entries = journal[last + 1:] if ended else journal
    if begun(entries, scheme.on_end or None):
        return entries, None
    if ended and ended.get("again") == PER[scheme.again_when](facts, entries):
        return entries, End(ended["ended"])
    if scheme.starts_when and not _true(scheme.starts_when, Env(facts)):
        return entries, End(ended["ended"] if ended else NOTHING)
    return entries, None


def active_tokens(scheme, facts, journal, live=None):
    """The tokens that have a decision now: `""` is the main token, a branch is `"<fork id>/<edge id>"`; derived, never stored."""
    if not any(n.kind == "fork" for n in scheme.nodes.values()):
        return [""]
    return list(dict.fromkeys(getattr(d, "token", "") for d in decide(scheme, facts, journal, live)))


def _held(journal, token=""):
    """The question of the daemon or the guard (an `asked` entry) of `token` that no step or start has followed since, else None."""
    for entry in reversed(journal):
        if not isinstance(entry, dict):
            continue
        if ("step" in entry or "started" in entry) and closing_token(entry) == token:
            return None
        if "asked" in entry and token_of(entry) == token:
            return Ask(entry["asked"], dict(entry.get("options") or {}), token) if entry.get("source") in HELD else None
    return None


class _Chain:
    """The decision from a position, with whether it is a question."""

    def __init__(self, scheme, facts, r):
        self.scheme, self.facts, self.r = scheme, facts, r
        self.question = False
        self.holding = False
        self.forked = ""        # the fork the token arrived at
        self.joined = ""        # the join the token arrived at
        self.source = ""

    def enter(self, node):
        """The token arrives at `node`: run it, hold, ask, end, or pass through a virtual node."""
        for _ in range(len(self.scheme.nodes) + 1):
            spec = self.scheme.nodes[node]
            if spec.kind in RUNS:
                return Step(node)
            if spec.kind == "ask":
                if spec.passes is not None:
                    return Wait(node)
                self.question = True
                return Ask(node, dict.fromkeys(spec.options, ""))
            if spec.kind == "end":
                return End(spec.reason or self._reason(node))
            if spec.kind == "wait" and not _true(spec.until or "false", Env(self.facts, self.r, self.source)):
                self.holding = not spec.interruptible
                return Wait(node)
            if spec.kind in ("wait", "xor"):
                edge = self.choose(node)
                target = self.route(edge) if edge else OWNER
                if target == OWNER:
                    return self._owner(node)
                self.source, node = node, target
                continue
            if spec.kind == "fork":
                self.forked = node
            elif spec.kind == "join":
                self.joined = node
            return Wait(node)
        return Ask(node, {})

    def _reason(self, node):
        last = self.r.path[-1] if self.r.path else None
        return f"{last.node}: {last.entry.get('result')}" if last else node

    def choose(self, node):
        """The first edge from `node` whose condition holds, else its default edge, else None."""
        env = Env(self.facts, self.r, node)
        return next((e for e in self.scheme.edges_from(node) if not e.when or _true(e.when, env)), None)

    def is_return(self, edge):
        return edge.return_ or edge.to in self.r.path_nodes()

    def limit(self, node):
        """The visits `node` may have: its `max_visits`, for a role node else its role's `rounds`; None is no limit."""
        spec = self.scheme.nodes.get(node)
        if spec is None:
            return None
        if spec.max_visits is not None:
            return spec.max_visits
        return self.r.live.rounds(role_of(spec, self.r.live)) if spec.kind == "role" else None

    def route(self, edge):
        """Where `edge` leads: the `on_limit` of the node it counts when it is a return edge and that node has used its visits (no `on_limit`: the owner)."""
        if self.is_return(edge):
            counted = edge.limit_of or edge.from_
            limit = self.limit(counted)
            if limit is not None and self.r.visits(counted) >= limit:
                return self.scheme.nodes[counted].on_limit or OWNER
        return edge.to

    def _owner(self, node):
        entry = self.r.latest(node) or {}
        self.question = entry.get("result") != FAILED
        return Ask(node, {})

    def leave(self, node):
        """The token leaves `node` by its first true edge."""
        edge = self.choose(node)
        target = self.route(edge) if edge else OWNER
        if target == OWNER:
            return self._owner(node)
        self.source = node
        return self.enter(target)


def _stale(scheme, facts, r, entries, settled):
    """The index of the first settled visit with a `per` fact whose recorded value is not its value now."""
    for i, visit in enumerate(r.path):
        if i >= settled:
            break
        for name in scheme.nodes[visit.node].per:
            found = fact(name)
            if found is not None and found.per is not None and entry_value(visit.entry, name) != found.per.now(facts, entries):
                return i
    return None


def _interrupt(scheme, facts, r, phase, waiting=False):
    """The decision of the first true interrupt of `phase` by `(order, id)`, else None."""
    env = Env(facts, r, "", waiting)
    for one in sorted(scheme.interrupts, key=lambda i: (i.order, i.id)):
        if one.phase == phase and _true(one.when, env):
            if one.return_ and scheme.nodes[one.to].kind in RUNS:
                return Step(one.to, via=one.via or one.id)
            return _Chain(scheme, facts, r).enter(one.to)
    return None


def _after(scheme, facts, r, chain, decision):
    """The `after` interrupts act on a step or a wait the chain ended at, not on a question, the end or a holding wait."""
    if chain.question or chain.holding or isinstance(decision, End):
        return decision
    return _interrupt(scheme, facts, r, "after", chain.holding) or decision


def _branch(scheme, facts, r, journal, fork, edge):
    """`(the decision of the token of `edge`, whether it arrived at its join)`; the decision is None for a token waiting at the join."""
    token = f"{fork}/{edge.id}"
    view = r.view(token)
    chain = _Chain(scheme, facts, view)
    last = view.path[-1] if view.path else None
    if held := _held(journal, token):
        return held, False
    if last is not None and last.entry.get("token") == token:
        decision = chain.leave(last.node)
    else:
        chain.source = fork
        decision = chain.enter(edge.to)
    if chain.joined:
        return None, True
    return (decision if isinstance(decision, End) else replace(decision, token=token)), False


def _tokens(scheme, facts, r, journal, chain):
    """The decisions of the tokens of the fork the main chain arrived at: one per active branch; when every branch is at the join,
    the main chain continues from the join's edges."""
    fork = chain.forked
    out, arrived = [], 0
    branches = scheme.edges_from(fork)
    for edge in branches:
        decision, at_join = _branch(scheme, facts, r, journal, fork, edge)
        if isinstance(decision, End):
            return [decision]
        arrived += at_join
        if decision is not None:
            out.append(decision)
    join = next((id for id in sorted(scheme.nodes) if scheme.nodes[id].kind == "join" and scheme.nodes[id].join_of == fork), fork)
    if branches and arrived == len(branches):
        chain.forked = ""
        ahead = chain.leave(join)
        if chain.forked:
            return _tokens(scheme, facts, r, journal, chain)
        return [ahead] if chain.question else [_after(scheme, facts, r, chain, ahead)]
    return out or [Wait(join)]


def _finish(scheme, facts, r, journal, chain, decision):
    return _tokens(scheme, facts, r, journal, chain) if chain.forked else [_after(scheme, facts, r, chain, decision)]


def decide(scheme, facts, journal, live):
    journal = [x for x in journal if isinstance(x, dict)]
    if stopping_of(journal):
        return [Wait("stopping")]       # the owner's Stop is open: no step starts
    entries, stopped = current_round(scheme, facts, journal)
    r = replay(scheme, entries, live)
    if first := _interrupt(scheme, facts, r, "first"):
        return [first]
    if stopped:
        return [stopped]
    if r.ended:
        return [End(r.ended)]
    if asked := _held(journal):
        return [asked]
    chain = _Chain(scheme, facts, r)
    if not r.path:
        ahead = chain.enter(scheme.start)
        ended = False
    else:
        last = r.path[-1]
        ahead = chain.leave(last.node)
        ended = isinstance(ahead, End)
    if chain.question:
        return [ahead]      # a question stays whatever the facts do
    if before := _interrupt(scheme, facts, r, "before"):
        return [before]
    if not r.path:
        return _finish(scheme, facts, r, journal, chain, ahead)
    if ended:
        return [ahead]      # the end of a round ignores `per`
    edge = chain.choose(last.node)
    settled = len(r.path)
    if edge is not None and chain.is_return(edge):      # the return re-runs the visits after its target: only those before it can be stale
        settled = max((i for i, visit in enumerate(r.path) if visit.node == edge.to), default=settled - 1)
    cut = _stale(scheme, facts, r, entries, settled)
    if cut is None:
        return _finish(scheme, facts, r, journal, chain, ahead)
    node = r.path[cut].node
    del r.path[cut:]
    chain = _Chain(scheme, facts, r)
    return _finish(scheme, facts, r, journal, chain, chain.enter(node))
