"""The journal facts a condition may read (spec §6): derived from the replay of the round alone, registered with `kind = "journal"`."""
from . import rounds, vocabulary
from .per import entry_value, new_work
from .agent import FAILED
from .fact_registry import Fact, fact, register
from .replay import role_of

CLEANED = ("ok", "kept")


def _result(r, node):
    entry = r.latest(node)
    return (entry or {}).get("result") or ""


def _data(r, node, key):
    entry = r.latest(node)
    return ((entry or {}).get("data") or {}).get(key)


def _after_abort(r, node):
    return any(v.node == node and v.after_abort for v in r.path)


def _repeats(r, node, key):
    last = r.history(node)[-2:]
    values = [(e.get("data") or {}).get(key) for e in last]
    return len(values) == 2 and bool(values[0]) and values[0] == values[1]


def _tagged(r, tag):
    return [n for n in r.path_nodes() if tag in r.scheme.nodes[n].tags]


def _reached(r, tag):
    return any(_result(r, n) != FAILED for n in _tagged(r, tag))


def _cleaned(r):
    return any(r.node_of(e) == r.scheme.on_end and e.get("result") in CLEANED for e in r.entries if isinstance(e, dict)) if r.scheme.on_end else False


def _stale(r, node, facts):
    """Whether the latest entry of `node` (also one the path has cut back since) recorded a `per` value that is another now."""
    entry = (r.history(node) or [None])[-1]
    if entry is None:
        return False
    entries = [e for e in r.entries if isinstance(e, dict)]
    for name in r.scheme.nodes[node].per:
        found = fact(name)
        if found is not None and found.per is not None and entry_value(entry, name) != found.per.now(facts, entries):
            return True
    return False


def _unseen(r, facts):
    """Whether a comment needs work that the snapshot of the round's last run of a role does not hold (an excursion's run included)."""
    return bool(new_work(facts.needs_work, [e for e in r.entries if isinstance(e, dict)]))


def _came_from(r, node, previous):
    """Whether the latest visit of `node` on the path follows a visit of `previous` (the node that sent the token to `node`)."""
    nodes = [visit.node for visit in r.path]
    return node in nodes and nodes.index(node) > 0 and nodes[nodes.index(node) - 1] == previous


def _limit_reached(r, node):
    """Whether `node` has used the visits it may have (its `max_visits`, for a role node else its role's `rounds`): the check a return edge makes."""
    spec = r.scheme.nodes[node]
    limit = spec.max_visits if spec.max_visits is not None else r.live.rounds(role_of(spec, r.live)) if spec.kind == "role" else None
    return limit is not None and r.visits(node) >= limit


def _role_answers(r, node):
    """Whether the question of `node`'s latest result goes to the role `questions.answered_by` names: it names one (not `owner`) and the
    question is not marked with a kind of `questions.always_owner`."""
    if r.live.setting("questions.answered_by") == vocabulary.OWNER:
        return False
    kind = _data(r, node, "kind")
    return not (isinstance(kind, str) and kind in (r.live.setting("questions.always_owner") or ()))


def _journal(name, type, read, args=(), **fields):
    register(Fact(name=name, type=type, args=args, kind="journal", read=read, **fields))


_journal("result", "string", _result, ("node",))
_journal("stale", "bool", _stale, ("node",), with_facts=True)      # the node's latest visit counted for a `per` value that changed since
_journal("unseen", "bool", _unseen, with_facts=True)      # a comment needing work that no run of a role in this round was shown
_journal("passed", "bool", lambda r, node: r.passed(node), ("node",))      # `passed()` without an argument: the interpreter binds the edge's `from` node
_journal("after_abort", "bool", _after_abort, ("node",))      # the node's visit on the path followed an `aborted` of it
_journal("visits", "int", lambda r, node: r.visits(node), ("node",))
_journal("fired", "int", lambda r, id: r.fired(id), ("interrupt",))
_journal("data", "string", _data, ("node", "string"), nullable=True)
_journal("repeats", "bool", _repeats, ("node", "string"))
_journal("visited", "bool", lambda r, tag: bool(_tagged(r, tag)), ("tag",))
_journal("reached", "bool", _reached, ("tag",))
_journal("passed_any", "bool", lambda r, tag: any(r.passed(n) for n in _tagged(r, tag)), ("tag",))
_journal("begun", "bool", lambda r: rounds.begun([e for e in r.entries if isinstance(e, dict)], r.scheme.on_end or None))
_journal("cleaned", "bool", _cleaned)
_journal("came_from", "bool", _came_from, ("node", "node"))      # the visit before the latest visit of the first node is a visit of the second
_journal("limit_reached", "bool", _limit_reached, ("node",))      # the node has used its visits: the return edge to it would take its `on_limit`
_journal("role_answers", "bool", _role_answers, ("node",))      # the question of the node's latest result is the answering role's (`questions.answered_by`, `questions.always_owner`)
_journal("setting", "string", lambda r, key: r.live.setting(key), ("setting",), nullable=True)
_journal("waiting", "bool", None)      # bound by the interpreter (task 13)
