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

The rule is the machine's (`Facts.rule`); kinds, tiebreak, intake and sources are each project's own. `sync` makes the
store's entries of a project what its sources list now. While no layer sets `[queue] kinds`, the owner's
`policy.priority` of controls.json is the kind order (`settings_for`), until that setting moves into the document.
The tick fills the slots through core/queue_dispatch.py.
"""
import dataclasses
from dataclasses import dataclass, field
from typing import Mapping

from . import queue_store

KIND_NAMES = ("pr_fix", "comment_reply", "colleague_review", "card", "epic")   # the kinds `kinds` and `sources` name
TIEBREAKS = ("queue_order", "oldest")
INTAKES = ("on", "off")
DEFAULTS = {"rule": "kinds_then_order", "kinds": KIND_NAMES, "tiebreak": "queue_order", "intake": "on",
            "sources": frozenset({"card", "epic", "pr_fix", "comment_reply"})}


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
    store does not track yet (`outside` on the machine, `project_outside` per project), and the kinds a project holds back
    from starting (`held`: they stay queued and keep their place in the project's `kinds` ranking)."""
    settings: Mapping[str, Settings]
    machine_limit: int
    project_limits: Mapping[str, object]
    outside: int = 0
    project_outside: Mapping[str, int] = field(default_factory=dict)
    held: Mapping[str, frozenset] = field(default_factory=dict)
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


def next(queue, running, facts, skip=()):
    """The entry to start now, or None. `queue`: the store's entries (only the `queued` ones are taken); `running`: the
    entries that hold a slot; `skip`: projects whose entries may not be picked now."""
    if facts.rule not in RULES:
        raise RuleError(f"unknown queue rule {facts.rule!r}; known: {', '.join(RULES)}")
    if len(running) + facts.outside >= facts.machine_limit:
        return None
    taken = {}
    for entry in running:
        taken[entry["project"]] = taken.get(entry["project"], 0) + 1
    candidates = []
    for position, entry in enumerate(queue):
        if entry["state"] != "queued" or entry["project"] in skip:
            continue
        own, limit = facts.of(entry["project"]), facts.project_limits.get(entry["project"])
        if own.intake != "on" or entry["kind"] not in own.kinds or entry["kind"] in facts.held.get(entry["project"], ()):
            continue
        if limit is not None and taken.get(entry["project"], 0) + facts.project_outside.get(entry["project"], 0) >= limit:
            continue
        candidates.append((position, entry))
    return RULES[facts.rule](candidates, facts)


def reserve_next(store, facts, *, now, skip=(), protect=None):
    """Picks with `next` and reserves the pick through the store; the reservation, or None when nothing may start. An entry
    another dispatcher reserved in between is left out and the next candidate is tried. `skip` leaves projects out of the pick
    (`next`). `protect(project)`, when given, is called with the pick's project before it is reserved: false leaves that
    project out of the picks that follow."""
    lost, skip = set(), set(skip)
    while True:
        entries = store.entries()
        running = [e for e in entries if e["state"] == "running"]
        chosen = next([e for e in entries if e["id"] not in lost], running, facts, skip)
        if chosen is None:
            return None
        if protect is not None and not protect(chosen["project"]):
            skip.add(chosen["project"])
            continue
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


def sync(store, settings, project, wanted, *, now):
    """Makes the store's entries of `project` what the sources list now (`store.sync`), the kinds `settings.sources`
    leave out dropped, but an item a reaction asked for (`payload.origin` REACTION) is kept. `wanted`: `[(kind, ref, payload)]` in the source's order."""
    return store.sync(project, tuple(queue_store.KINDS),
                      [item for item in wanted if accepts(settings, item[0]) or (item[2] or {}).get("origin") == queue_store.REACTION],
                      now=now)


WORK_KINDS = {"pr_fixes": ("pr_fix", "comment_reply", "colleague_review"), "cards": ("card", "epic")}   # the kinds of a `controls.WORKS` entry


def legacy_kinds(priority):
    """The kind order of the owner's `policy.priority` (controls.json: `pr_fixes`, `cards`): the default priority is the
    default `kinds`."""
    order = [kind for work in priority for kind in WORK_KINDS.get(work, ())]
    return tuple(order + [kind for kind in KIND_NAMES if kind not in order])


def settings_for(document, priority=None):
    """The settings of a workflow document. While no layer sets `[queue] kinds`, the owner's `policy.priority` of
    controls.json is the kind order (until it moves into the document)."""
    own = settings_of(document.queue)
    if priority and document.layer("queue.kinds").startswith("preset"):
        own = dataclasses.replace(own, kinds=legacy_kinds(priority))
    return own
