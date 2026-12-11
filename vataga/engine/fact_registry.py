"""The registry of facts a condition may read: a typed value, live (read through a port) or journal (derived from the journal alone).

A new need adds an entry here, never syntax. Live facts are one per `ports.Facts` attribute (name = attribute); an attribute whose type cannot be
stated (a tuple of objects) is listed in `UNEXPOSED` with the reason, never registered as `any`.
"""
import re
from dataclasses import dataclass
from typing import Callable
from fnmatch import fnmatchcase

from . import per, ports


@dataclass(frozen=True)
class Cost:
    calls: int = 0              # requests one read makes at most
    rate: str = "free"          # free | per_poll (read on every poll) | per_decision (read only when a live expression names it)


@dataclass(frozen=True)
class PerKind:
    now: Callable               # (facts, round entries) -> str | None: the value now
    recorded: Callable          # (facts, round entries) -> str | None: what an entry records


@dataclass(frozen=True)
class Fact:
    name: str
    type: str                   # bool | int | string | list<string>
    args: tuple = ()            # kinds of arguments: "node" "interrupt" "tag" "string" "setting"
    kind: str = "live"          # live | journal
    nullable: bool = False
    enum: tuple = ()
    ports: tuple = ()           # "<port>.<method>", port in tracker | host | git
    cost: Cost = Cost()
    wakes: bool = True          # a live fact a condition names joins the daemon's change fingerprint
    secret: bool = False
    read: Callable | None = None    # live: (facts) -> value; journal: (replay, *args) -> value
    per: PerKind | None = None
    wake: Callable | None = None    # live with args: (facts) -> the value the daemon's fingerprint takes in place of a call
    with_facts: bool = False        # journal: the read also gets the live facts, `read(replay, *args, facts=facts)`


FACTS: dict[str, Fact] = {}

UNEXPOSED = {
    "task": "an object (the tracker's task); its parts are the facts title, url and closed",
    "subject": "an object (the task or the epic the reference works on)",
    "mention": "an object (the comment a mention reference is about)",
    "finding": "the text of the finding record (location, what was seen, why, status): what a role is told, not a value a condition decides on",
    "remainder": "the text a role is told about a remainder, not a value a condition decides on",
    "threads": "a tuple of thread objects; the fact `threads` is its digest",
    "members_in": "a tuple of numbers of the tasks delivered into an epic's branch; no list<int> type",
    "members_pending": "a tuple of numbers; the fact `members_not_ready` is its scalar projection",
    "members_set": "an encoding of the epic's tasks and their states; the fact `members` is it",
    "wait_note": "free text that explains a wait on the row, not a value a condition decides on",
    "changed_paths": "a tuple of paths; the fact `touched(glob)` is its predicate",
    "blocked": "a tuple of numbers and texts; the fact `blocked_reason` is its text",
}


def register(fact: Fact) -> None:
    FACTS[fact.name] = fact


def fact(name: str) -> Fact | None:
    return FACTS.get(name)


def _live(name, type, reads=None, **fields):
    register(Fact(name=name, type=type, read=reads or (lambda facts: getattr(facts, name)), **fields))


_FENCE_LINE = re.compile(r"(\s*)(`{3,}|~{3,}|)(.*)")


def _sections(body):
    """The `## ` headings of a body in order, the text after `## ` stripped; a fenced code block holds none."""
    found, opened = [], None          # the open fence: (its indent, its run of ``` or ~~~)
    for line in (body or "").splitlines():
        indent, run, rest = _FENCE_LINE.match(line).groups()
        if opened:
            if run.startswith(opened[1]) and not rest.strip() and len(indent) <= opened[0] + 3:
                opened = None
        elif run and not (run[0] == "`" and "`" in rest):       # ```a``` is inline code, not a fence
            opened = len(indent), run
        elif line.startswith("## "):
            found.append(line[3:].strip())
    return found


_POLL, _DECISION = "per_poll", "per_decision"

# A derived fact is free: it costs what the fact it derives from costs. Costs are counted from `ports.read_facts` (vataga/engine/ports.py:307-331), `ports.local_facts` (ports.py:334-345),
# `ports.stacking` (ports.py:287-297) and `works_on.task_facts` (vataga/engine/works_on.py:74-98).
_live("head", "string", nullable=True, ports=("host.pr_for_branch", "host.branch_head"), cost=Cost(2, _POLL),      # ports.py:318-319
      per=PerKind(now=per.PER["head"], recorded=per.PER["head"].recorded_value))
_live("base", "string", ports=("host.pr_for_branch", "host.default_branch"), cost=Cost(2, _POLL))               # ports.py:318,320
_live("pr", "int", nullable=True, ports=("host.pr_for_branch",), cost=Cost(1, _POLL))                           # ports.py:318
_live("checks", "string", enum=ports.CHECKS, ports=("host.checks",), cost=Cost(1, _POLL))                       # ports.py:327
_live("closed", "bool", ports=("tracker.task",), cost=Cost(1, _POLL))                                           # ports.py:315, works_on.py:79
_live("base_ahead", "int", ports=("git.base_ahead",), cost=Cost(1, _POLL))                                      # ports.py:329
_live("conflict", "bool", ports=("git.conflict",), cost=Cost(1, _POLL))                                         # ports.py:330
_live("wanted", "string", ports=("tracker.blockers", "host.pr_for_branch"), cost=Cost(2, _POLL))                # ports.py:287,297
_live("commit", "string", nullable=True, ports=("git.commit",), cost=Cost(1, _POLL),                            # ports.py:331
      per=PerKind(now=per.PER["commit"], recorded=per.PER["commit"].recorded_value))
_live("reviewed", "bool", ports=("host.reviews_by",), cost=Cost(1, _POLL))                                      # works_on.py:334
_live("unreviewed", "bool", lambda facts: not facts.reviewed)
_live("title", "string")                                          # works_on.py:90
_live("url", "string")                                            # works_on.py:90
_live("target", "string")                                                                                       # ports.py:320: a setting or the journal, no request
_live("checkout_busy", "bool", ports=("git.checkout_busy",), cost=Cost(1, _DECISION))                           # works_on.py:95
_live("epic", "string", nullable=True, ports=("tracker.epic_of",), cost=Cost(1, _POLL))                         # works_on.py:92
_live("origin", "int", nullable=True)                                                                           # ports.py: the task a reference that is no task came from
_live("origin_epic", "string", nullable=True)                                                                   # ports.py: the epic of that task, when recorded
_live("in_epic_branch", "bool")                                                                                 # works_on.py:92: wanted == the epic branch (a stacked member is not)
_live("epic_branch_ready", "bool", ports=("git.branch_head",), cost=Cost(1, _POLL))                             # works_on.py:92
_live("earlier_members_pending", "bool", ports=("tracker.epic_tasks", "tracker.blockers"), cost=Cost(2, _POLL)) # works_on.py:92
_live("labels", "list<string>", lambda facts: list(facts.subject.labels) if facts.subject is not None else [])      # the subject's labels: no request
_live("sections", "list<string>", lambda facts: _sections(facts.subject.body if facts.subject is not None else ""))
_live("scenario_tags", "list<string>", lambda facts: list(facts.scenario_tags))   # filled only while surfaces are chosen; empty elsewhere
_live("members_open", "int", lambda facts: len(facts.members_open))
_live("members", "string", lambda facts: facts.members_set,
      per=PerKind(now=per.PER["members"], recorded=per.PER["members"].recorded_value))
_live("members_not_ready", "bool", lambda facts: facts.members_not_ready)
_live("checks_pending", "bool", lambda facts: facts.checks_pending)
_live("touched", "bool", lambda facts, glob: any(fnmatchcase(path, glob) for path in facts.changed_paths),     # fnmatch: `*` and `**` cross `/`
      args=("string",), ports=("git.changed_paths",), cost=Cost(1, _DECISION),                                  # works_on.py:110
      wake=lambda facts: tuple(facts.changed_paths))
_live("needs_work", "bool", lambda facts: bool(facts.needs_work), ports=("host.threads",), cost=Cost(1, _DECISION))   # works_on.py:97,236
_live("no_setup", "bool")                                          # run.read
_live("setup_mark", "string")                                     # run.read: the marker of the worktree
_live("setup", "string", lambda facts: facts.setup_mark,
      per=PerKind(now=per.PER["setup"], recorded=per.PER["setup"].recorded_value))
_live("blocked_reason", "string", lambda facts: ports.blocked_reason(facts.blocked))
_live("threads", "string", lambda facts: per.work_digest(facts.needs_work),
      per=PerKind(now=per.PER["threads"], recorded=per.PER["threads"].recorded_value))
