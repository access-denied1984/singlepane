"""The interpreter of a scheme: the next decision from the scheme, the facts, the journal and the live settings alone.

`decide` replays the round onto the scheme, finds the position of the token (the start node, the node after the last visit, or the
first visit a `per` fact made stale), and follows the edges from there to the first node that needs something: a step to run,
a wait that holds, a question for the owner or the end. Nothing is stored: the same inputs give the same decisions.

A *question* is a result the scheme routes nowhere (`@owner` after a result that is not `failed`), an `ask` node without `passes`
and an `asked` entry of the daemon or the guard: it stays whatever the facts do. A *gate* is an `ask` with `passes` or an `@owner`
after a `failed` result: it is stale with the `per` facts of its node like any visit.
"""
from . import cel, journal_facts  # noqa: F401  (registers the journal facts)
from .agent import FAILED
from .decisions import Ask, End, Step, Wait
from .fact_registry import fact
from .per import PER, entry_value
from .replay import STOPPED, Live, replay  # noqa: F401
from .rounds import NOTHING, begun, last_ended, stopping_of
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
            return found.read(self.facts)
        return self.call(head, ())

    def call(self, name, args):
        found = fact(name)
        if found is None or found.kind != "journal" or self.replay is None:
            return None
        if name == "waiting":
            return self.waiting
        if name == "passed" and not args:
            args = (self.node,)
        try:
            return found.read(self.replay, *args)
        except (KeyError, TypeError):
            return None


def _true(text, env):
    return cel.evaluate(cel.parse(text), env) is True


def current_round(scheme, facts, journal):
    """`(the entries of the round now, the End when no round is to start)`: after an `ended` a scheme with `again_when` starts a new
    round only when that fact is not the value the last round worked on; `starts_when` gates the start of a round only."""
    journal = [x for x in journal if isinstance(x, dict)]      # a torn entry is no entry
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


def active_tokens(scheme, facts, journal):
    return [""]


def _held(journal):
    """The question of the daemon or the guard (an `asked` entry) that no step or start has followed since, else None."""
    for entry in reversed(journal):
        if not isinstance(entry, dict):
            continue
        if "step" in entry or "started" in entry:
            return None
        if "asked" in entry:
            return Ask(entry["asked"], dict(entry.get("options") or {})) if entry.get("source") in HELD else None
    return None


class _Chain:
    """The decision from a position, with whether it is a question and the edge the last node left by."""

    def __init__(self, scheme, facts, r):
        self.scheme, self.facts, self.r = scheme, facts, r
        self.question = False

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
                return Wait(node)
            if spec.kind in ("wait", "xor"):
                edge = self.choose(node)
                if edge is None or edge.to == OWNER:
                    return self._owner(node)
                self.source, node = node, edge.to
                continue
            return Wait(node)       # fork and join arrive with the tokens (task 15)
        return Ask(node, {})

    source = ""

    def _reason(self, node):
        last = self.r.path[-1] if self.r.path else None
        return f"{last.node}: {last.entry.get('result')}" if last else node

    def choose(self, node):
        """The first edge from `node` whose condition holds, else its default edge, else None."""
        env = Env(self.facts, self.r, node)
        return next((e for e in self.scheme.edges_from(node) if not e.when or _true(e.when, env)), None)

    def _owner(self, node):
        entry = self.r.latest(node) or {}
        self.question = entry.get("result") != FAILED
        return Ask(node, {})

    def leave(self, node):
        """The token leaves `node` by its first true edge."""
        edge = self.choose(node)
        if edge is None:
            return self._owner(node)
        if edge.to == OWNER:
            return self._owner(node)
        self.source = node
        return self.enter(edge.to)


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


def decide(scheme, facts, journal, live):
    journal = [x for x in journal if isinstance(x, dict)]
    if stopping_of(journal):
        return [Wait("stopping")]       # the owner's Stop is open: no step starts
    entries, stopped = current_round(scheme, facts, journal)
    r = replay(scheme, entries, live)
    if stopped:
        return [stopped]
    if r.ended:
        return [End(r.ended)]
    if asked := _held(journal):
        return [asked]
    chain = _Chain(scheme, facts, r)
    if not r.path:
        return [chain.enter(scheme.start)]
    last = r.path[-1]
    ahead = chain.leave(last.node)
    if chain.question or (isinstance(ahead, End) and r.passed(last.node)):
        return [ahead]      # a question stays whatever the facts do; the end of a round ignores `per`
    edge = chain.choose(last.node)
    returned = edge is not None and (edge.return_ or edge.to in r.path_nodes())
    cut = _stale(scheme, facts, r, entries, len(r.path) - 1 if returned else len(r.path))
    if cut is None:
        return [ahead]
    node = r.path[cut].node
    del r.path[cut:]
    chain = _Chain(scheme, facts, r)
    return [chain.enter(node)]
