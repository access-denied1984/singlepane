"""What `harness tick` plans from: a neutral port and the one planner over it.

The harness owns this contract. A tracker adapter implements it for its own data (`forgejo_plan.py`,
`acmetrack_plan.py`), independently of the others, and registers a `PortFactory` under the project's `tracker` name; the
planner sees only the types below: card numbers, edges, tags and normalized reasons, never a status, a column, a
label scheme, a pull request or an API field. Delivery (pull requests, a stack of branches) is another boundary: the
planner takes a `accepts(blocker)` hook from it and does not know why a delivery accepts an open blocker.

A port has `access() -> Access`, `epic(ref) -> [Member]`, `card(number) -> Card` and `title(number) -> str`; for the
owner's queue picker `epics()` -> `[{name, total, completed}]` and `open_cards()` -> `[{number, title, status}]`.
"""
from dataclasses import dataclass, field
from typing import Callable

from .next_cards import order as dependency_order


class PortError(Exception):
    """The project has no port, or a port cannot answer."""


@dataclass(frozen=True)
class Access:
    ok: bool
    reason: str | None = None       # "scope" (the credential may not read cards) or "unreachable"


@dataclass(frozen=True)
class Member:
    """A card of an epic: its number, the numbers that block it (anywhere in the repository) and the watched tags."""
    number: int
    blockers: tuple = ()
    tags: frozenset = frozenset()


@dataclass(frozen=True)
class Blocker:
    number: int
    settled: bool                   # it no longer holds the card back: finished, or counted as such by its process


@dataclass(frozen=True)
class Card:
    number: int
    takeable: bool                  # open, prepared and free for the owner's process, blockers aside
    why: str | None = None          # when not takeable: "closed", "not-ready", "invalid-form" or "owned"
    blockers: tuple = ()
    tags: frozenset = frozenset()


@dataclass(frozen=True)
class Wait:
    """Why a card is not started: skipped, busy, cycle, external-blocker, blocked (`cards` are the blockers) or the
    card's own reason (`Card.why`)."""
    kind: str
    cards: tuple = ()


@dataclass(frozen=True)
class Plan:
    order: list                     # the cards considered, in the order they are tried
    ready: list                     # of them, those that may start now
    waiting: dict                   # card number -> Wait, for every card that is not finished and not ready
    cycles: dict                    # epic name -> numbers caught in a cycle
    denied: str | None = None       # an `Access.reason`: nothing was read


@dataclass(frozen=True)
class PortFactory:
    build: Callable                 # (project) -> port
    preview_only: Callable = lambda project: False   # (project) -> bool, without any call: a project the tick may only show


PORTS: dict = {}


def register_port(name, preview_only=lambda project: False):
    """`@register_port("name")` on a function `factory(project) -> port`, in a module the harness imports."""
    def decorate(factory):
        PORTS[name] = PortFactory(factory, preview_only)
        return factory
    return decorate


def build_port(project):
    if project.tracker not in PORTS:
        raise PortError(f"project {project.name}: tracker {project.tracker!r} has no planning port "
                        f"(known: {', '.join(sorted(PORTS))})")
    return PORTS[project.tracker].build(project)


def preview_only(project):
    """Whether the tick may only show this project's plan: it starts nothing, writes nothing, sweeps nothing. An
    unknown tracker is not a preview: it has no plan to show."""
    found = PORTS.get(project.tracker)
    return bool(found and found.preview_only(project))


def plan(port, entries, skip=frozenset(), busy=frozenset(), skip_tags=frozenset(), accepts=lambda blocker: False):
    """The plan of one project's queue entries (controls.py): an epic gives its cards in dependency order, a card
    itself; a card listed twice is tried at its first place.

    `skip` (owner's cards) and `skip_tags` remove candidates, not their edges; `busy` are cards with a run;
    `accepts(blocker number)` is the delivery's word that an open blocker is enough."""
    access = port.access()
    if not access.ok:
        return Plan([], [], {}, {}, denied=access.reason)
    skip_tags = frozenset(skip_tags)
    members, order, cycles, entry_of = {}, [], {}, {}
    for entry in entries:
        if entry["kind"] == "card":
            card = port.card(entry["number"])
            found = [Member(card.number, tuple(b.number for b in card.blockers), card.tags)]
            numbers, cycle = [card.number], []
        else:
            found = list(port.epic(entry["name"]))
            numbers, cycle = dependency_order([{"number": m.number, "deps": list(m.blockers)} for m in found])
            if cycle:
                cycles[entry["name"]] = cycle
        for member in found:
            members.setdefault(member.number, member)
            entry_of.setdefault(member.number, {m.number for m in found})
        order += [n for n in numbers if n not in order]
    waiting = {n: Wait("cycle") for cycle in cycles.values() for n in cycle}
    waiting.update({n: Wait("skipped") for n in members if n in skip or members[n].tags & skip_tags})
    order = [n for n in order if n not in waiting]
    ready = []
    for number in order:
        if number in busy:
            waiting[number] = Wait("busy")
            continue
        card = port.card(number)
        if not card.takeable:
            if card.why != "closed":
                waiting[number] = Wait(card.why or "not-ready")
            continue
        held = [b.number for b in card.blockers if not b.settled and not accepts(b.number)]
        outside = [n for n in held if n not in entry_of[number]]
        if outside:
            waiting[number] = Wait("external-blocker", tuple(sorted(outside)))
        elif held:
            waiting[number] = Wait("blocked", tuple(sorted(held)))
        else:
            ready.append(number)
    return Plan(order, ready, dict(sorted(waiting.items())), cycles)
