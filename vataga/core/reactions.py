"""The reactions of a workflow: `[[reactions]]` rows `{event, phases, when, do}` that say what an event does to a run.

    [[reactions]]
    event = "pr.closed"            # a `core/events.py` kind
    phases = ["*"]                 # run phases the row applies in; `*` is any
    when = ["not merged"]          # predicates, all true; empty = always
    do = ["decline"]               # actions, run in order

The rows are evaluated in file order and the first row that matches wins; an event no row matches changes nothing.
A predicate or an action is written `name` or `name(arg, ...)` (`unanswered_threads(1)`, `enqueue(pr_fix)`), a predicate
may be negated with `not `. Predicates and actions are registered here with typed arguments (`PREDICATES`, `ACTIONS`);
a name that is not registered, an argument of the wrong type or an unknown event or phase refuses the row at load.
The callables that decide and act are bound to the names by the handlers (`bind_predicate`, `bind_action`); an entry
with no callable bound fails when it is evaluated, not silently.
"""
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import events, queue_rule

ANY = "*"
# The phases of a run (core/kanban_run.py `PHASES` and the outcomes a run ends in).
PHASES = ("PREPARE", "RUNNING", "VERIFY_FIX", "ITEMS_OPEN", "WAITING_DECISION", "STATUS_PENDING", "WAITING_OWNER",
          "NO_CHANGES", "PREPARE_FAILED", "START_FAILED", "PR_OPEN", "PUBLISHED", "IN_BATCH", "MERGED", "PAUSED",
          "REVIEWED", "DECLINED", "SYNCED")
STATUS_OPS = ("write", "recompute", "restore_intent", "hold")
PHASE_CHANGING = ("deliver", "follow_pr", "decline")        # the actions that move the run to another phase


class ReactionError(Exception):
    """A row that is wrong (at load) or a registry entry that cannot run (at evaluation)."""


def _int(value):
    return type(value) is int


def _str(value):
    return isinstance(value, str) and bool(value.strip())


def _kind(value):
    return _str(value) and value in queue_rule.KIND_NAMES


def _op(value):
    return _str(value) and value in STATUS_OPS


# argument types: name -> (check, what it must be)
ARG_TYPES = {"int": (_int, "an integer"), "str": (_str, "a non-empty text"),
             "kind": (_kind, f"one of {', '.join(queue_rule.KIND_NAMES)}"), "op": (_op, f"one of {', '.join(STATUS_OPS)}")}


@dataclass
class Entry:
    """One registered predicate or action: its name, the types of its arguments and the callable bound to it."""
    name: str
    args: tuple = ()
    body: Optional[Callable] = field(default=None, compare=False)
    doc: str = ""


def _registry(*entries):
    return {entry.name: entry for entry in entries}


PREDICATES = _registry(
    Entry("unanswered_threads", ("int",), doc="open review threads whose last comment is not the owner's, count >= min"),
    Entry("live_run", ("str",), doc="a run of the kind is not over for the subject"),
    Entry("status_is", ("str",), doc="the card's status equals the project's named status"),
    Entry("merged", doc="the run's PR is merged"),
    Entry("merge_final", doc="the merge was made by this run and no stacked merge is owed"),
    Entry("card_has_new_pr", doc="the event's PR is not yet held by any run of the card"),
    Entry("base_equals_head", doc="the PR's base and head commits are equal (nothing to merge)"),
    Entry("human_change", doc="the journal judged the card's last status change as made by a human"),
)
ACTIONS = _registry(
    Entry("deliver", doc="deliver the run"),
    Entry("record", doc="record the event on the run"),
    Entry("follow_pr", doc="follow the run's PR to its outcome"),
    Entry("decline", doc="decline the run"),
    Entry("enqueue", ("kind",), doc="add an entry of the kind to the queue"),
    Entry("dequeue", doc="drop the subject's entry from the queue"),
    Entry("owner_item", ("str",), doc="open an owner item with the reason"),
    Entry("cleanup", doc="clean up what the run left"),
    Entry("orphans", doc="the runs of a deleted card: clean up or route, as `reconcile.orphans` says"),
    Entry("resume", doc="resume what the run does by itself"),
    Entry("retarget", doc="retarget the run's PR"),
    Entry("sync", doc="sync the run with its PR"),
    Entry("start_role", ("str",), doc="start the role"),
    Entry("status", ("op",), doc="the card's status: write | recompute | restore_intent | hold"),
)


def bind_predicate(name, body):
    PREDICATES[name].body = body


def bind_action(name, body):
    ACTIONS[name].body = body


@dataclass(frozen=True)
class Call:
    """A predicate or an action named in a row with its arguments; `negated` only for a predicate."""
    name: str
    args: tuple = ()
    negated: bool = False

    def text(self):
        shown = f"{self.name}({', '.join(str(a) for a in self.args)})" if self.args else self.name
        return f"not {shown}" if self.negated else shown


@dataclass(frozen=True)
class Row:
    event: str
    phases: tuple
    when: tuple
    do: tuple

    def matches_phase(self, phase):
        return ANY in self.phases or phase in self.phases


CALL = re.compile(r"\s*(not\s+)?([a-z][a-z0-9_]*)\s*(?:\((.*)\))?\s*$", re.S)


def _literal(token):
    token = token.strip()
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _call(text, registry, what):
    if not isinstance(text, str):
        raise ValueError(f"{what} must be a text such as \"name\" or \"name(arg)\", not {text!r}")
    found = CALL.fullmatch(text)
    if found is None:
        raise ValueError(f"{what} {text!r} is not of the form name or name(arg, ...)")
    negation, name, inside = found.groups()
    if name not in registry:
        raise ValueError(f"unknown {what} {name!r}; the {what}s are {', '.join(registry)}")
    if negation and registry is not PREDICATES:
        raise ValueError(f"{what} {name!r} cannot be negated")
    entry = registry[name]
    given = [_literal(token) for token in inside.split(",")] if inside is not None and inside.strip() else []
    if len(given) != len(entry.args):
        raise ValueError(f"{what} {name!r} takes {len(entry.args)} argument(s), got {len(given)}")
    for value, kind in zip(given, entry.args):
        check, wanted = ARG_TYPES[kind]
        if not check(value):
            raise ValueError(f"{what} {name!r} takes {wanted} as {kind}, not {value!r}")
    return Call(name, tuple(given), bool(negation))


def _list(value, what):
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{what} must be a list, not {value!r}")
    return value


def parse_row(table):
    """One `[[reactions]]` table as a `Row`; ValueError names what is wrong."""
    if not isinstance(table, dict):
        raise ValueError(f"must be a table, not {table!r}")
    unknown = sorted(set(table) - {"event", "phases", "when", "do"})
    if unknown:
        raise ValueError(f"unknown key {', '.join(unknown)}")
    event = table.get("event")
    if event not in events.KINDS:
        raise ValueError(f"unknown event {event!r}; the events are {', '.join(events.KINDS)}")
    phases = _list(table.get("phases", [ANY]), "phases")
    for phase in phases:
        if phase != ANY and phase not in PHASES:
            raise ValueError(f"unknown phase {phase!r}; the phases are {ANY}, {', '.join(PHASES)}")
    if not phases or len(set(phases)) != len(phases):
        raise ValueError(f"phases must be a non-empty list of distinct phases, not {list(phases)!r}")
    when = tuple(_call(item, PREDICATES, "predicate") for item in _list(table.get("when", []), "when"))
    do = tuple(_call(item, ACTIONS, "action") for item in _list(table.get("do"), "do")) if "do" in table else ()
    if not do:
        raise ValueError("do must name at least one action")
    return Row(event, tuple(phases), when, do)


def parse(tables, layer):
    """The rows of one layer's `reactions` list; the row's number and event are in every error."""
    from ..settings.workflow import WorkflowError
    if not isinstance(tables, (list, tuple)):
        raise WorkflowError(f"workflow: {layer}: reactions must be a list of [[reactions]] tables, not {tables!r}")
    rows = []
    for number, table in enumerate(tables, 1):
        try:
            rows.append(parse_row(table))
        except ValueError as error:
            named = table.get("event") if isinstance(table, dict) else None
            raise WorkflowError(f"workflow: {layer}: reactions row {number}"
                                f"{f' ({named})' if isinstance(named, str) else ''}: {error}") from None
    return tuple(rows)


def overlay(base, rows):
    """`base` with the rows of every event `rows` names replaced by `rows` of that event; the replacement stands where the
    first replaced row stood, an event `base` lacks is added at the end."""
    mine = {}
    for row in rows:
        mine.setdefault(row.event, []).append(row)
    out, placed = [], set()
    for row in base:
        if row.event not in mine:
            out.append(row)
        elif row.event not in placed:
            placed.add(row.event)
            out.extend(mine[row.event])
    out.extend(row for event, new in mine.items() if event not in placed for row in new)
    return tuple(out)


def _holds(call, context):
    body = PREDICATES[call.name].body
    if body is None:
        raise ReactionError(f"predicate {call.name!r} has no callable bound")
    return bool(body(context, *call.args)) != call.negated


def match(rows, event, phase, context=None):
    """The first row of `rows` for the kind of `event` (a kind name) in `phase` whose predicates all hold, else None."""
    for row in rows:
        if row.event == event and row.matches_phase(phase) and all(_holds(call, context) for call in row.when):
            return row
    return None


def in_order(row):
    """The actions of `row` as they run: in the row's order, except that `status(...)` goes before the first action that
    changes the run's phase (the status is written for the phase the run is in)."""
    calls = list(row.do)
    first = next((i for i, call in enumerate(calls) if call.name in PHASE_CHANGING), None)
    if first is None:
        return calls
    return calls[:first] + [c for c in calls[first:] if c.name == "status"] + [c for c in calls[first:] if c.name != "status"]


def run(row, context=None):
    """Runs the actions of `row` in order (`in_order`); returns the results of their callables."""
    results = []
    for call in in_order(row):
        body = ACTIONS[call.name].body
        if body is None:
            raise ReactionError(f"action {call.name!r} has no callable bound")
        results.append(body(context, *call.args))
    return results


def react(rows, event, phase, context=None):
    """`match` then `run`; None when no row matched (the event is only recorded on the run)."""
    row = match(rows, event, phase, context)
    return None if row is None else run(row, context)
