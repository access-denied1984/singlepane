"""The queue rule: which queued entry starts when a slot frees (`slot.free`, `queue.changed`).

`next(queue, running, facts)` reads a snapshot of the queue store's entries (core/queue_store.py) and returns the entry
to start, or None. A named rule (`[queue] rule`, RULES) ranks the entries that may start now; a new rule is one entry of
RULES. The shipped `kinds_then_order` orders by the position of the entry's kind in the project's `[queue] kinds`, then by
`[queue] tiebreak` (`queue_order`: the place in the queue, `oldest`: the earliest `added_at`).

An entry may start when its project takes new work (`[queue] intake = on`), its kind is listed in the project's `kinds`
(an unlisted kind never starts), and neither the machine limit nor the project's `max_active` is reached; a project that
cannot start anything leaves the others starting. `reserve_next` reserves the pick through the store's lock, and falls to
the next candidate when another dispatcher took it first. `[queue] sources` says which kinds the detections may add for a
project (`accepts`, `add`); the detections themselves only call `add`.

The rule is the machine's (`Facts.rule`); kinds, tiebreak, intake and sources are each project's own.
"""
from dataclasses import dataclass, field
from typing import Mapping

KIND_NAMES = ("pr_fix", "comment_reply", "colleague_review", "card", "epic")   # the kinds `kinds` and `sources` name
TIEBREAKS = ("queue_order", "oldest")
INTAKES = ("on", "off")
DEFAULTS = {"rule": "kinds_then_order", "kinds": KIND_NAMES, "tiebreak": "queue_order", "intake": "on",
            "sources": frozenset({"card", "epic", "pr_fix"})}


class RuleError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    """One project's `[queue]` table."""
    rule: str
    kinds: tuple
    tiebreak: str
    intake: str
    sources: frozenset


def settings_of(table):
    """The settings of a workflow document's `queue` group."""
    return Settings(rule=table.rule, kinds=tuple(table.kinds), tiebreak=table.tiebreak, intake=table.intake,
                    sources=frozenset(table.sources))


@dataclass(frozen=True)
class Facts:
    """What the rule decides with besides the entries: the settings of each project (a project without any has the
    DEFAULTS), the machine's slot limit and the projects' `max_active` (None: only the machine limit), and the runs the
    store does not track yet (`outside` on the machine, `project_outside` per project)."""
    settings: Mapping[str, Settings]
    machine_limit: int
    project_limits: Mapping[str, object]
    outside: int = 0
    project_outside: Mapping[str, int] = field(default_factory=dict)
    rule: str = DEFAULTS["rule"]

    def of(self, project):
        return self.settings.get(project) or Settings(**DEFAULTS)


def kinds_then_order(candidates, facts):
    """`candidates`: `[(position, entry)]` that may start now. The one whose kind is first in its project's `kinds`; ties
    by the project's `tiebreak`."""
    def rank(item):
        position, entry = item
        own = facts.of(entry["project"])
        later = (entry["added_at"] if own.tiebreak == "oldest" else 0, position)
        return own.kinds.index(entry["kind"]), later
    return min(candidates, key=rank, default=(None, None))[1]


RULES = {"kinds_then_order": kinds_then_order}


def next(queue, running, facts):
    """The entry to start now, or None. `queue`: the store's entries (only the `queued` ones are taken); `running`: the
    entries that hold a slot."""
    if facts.rule not in RULES:
        raise RuleError(f"unknown queue rule {facts.rule!r}; known: {', '.join(RULES)}")
    if len(running) + facts.outside >= facts.machine_limit:
        return None
    taken = {}
    for entry in running:
        taken[entry["project"]] = taken.get(entry["project"], 0) + 1
    candidates = []
    for position, entry in enumerate(queue):
        if entry["state"] != "queued":
            continue
        own, limit = facts.of(entry["project"]), facts.project_limits.get(entry["project"])
        if own.intake != "on" or entry["kind"] not in own.kinds:
            continue
        if limit is not None and taken.get(entry["project"], 0) + facts.project_outside.get(entry["project"], 0) >= limit:
            continue
        candidates.append((position, entry))
    return RULES[facts.rule](candidates, facts)


def reserve_next(store, facts, *, now):
    """Picks with `next` and reserves the pick through the store; the reservation, or None when nothing may start. An entry
    another dispatcher reserved in between is left out and the next candidate is tried."""
    lost = set()
    while True:
        entries = store.entries()
        running = [e for e in entries if e["state"] == "running"]
        chosen = next([e for e in entries if e["id"] not in lost], running, facts)
        if chosen is None:
            return None
        taken = store.reserve(chosen["id"], now=now, machine_limit=facts.machine_limit,
                              project_limit=facts.project_limits.get(chosen["project"]), outside=facts.outside,
                              project_outside=facts.project_outside.get(chosen["project"], 0))
        if taken is not None:
            return taken
        lost.add(chosen["id"])


def accepts(settings, kind):
    """True when a detection may add an entry of `kind` for the project that has `settings`."""
    return kind in settings.sources


def add(store, settings, kind, project, ref, payload=None, *, now):
    """`store.add` for a detection: the new entry, or None when the project's `sources` leave the kind out or the entry
    is already stored."""
    return store.add(kind, project, ref, payload, now=now) if accepts(settings, kind) else None


def work_order(settings):
    """The kinds of work the tick runs, in the order of `kinds`: `pr_fixes` for `pr_fix`, `cards` for `card` and `epic`
    (the other kinds have no pass of their own yet)."""
    order = []
    for kind in settings.kinds:
        work = {"pr_fix": "pr_fixes", "card": "cards", "epic": "cards"}.get(kind)
        if work and work not in order:
            order.append(work)
    return order
