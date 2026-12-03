"""What `singlepane tick` plans from: a neutral port and the one planner over it.

The harness owns this contract. A tracker adapter implements it for its own data (`forgejo_plan.py`,
the plan module of a tracker plugin), independently of the others, and is handed out by the project's tracker client; the
planner sees only the types below: card numbers, edges, tags and normalized reasons, never a status, a column, a
label scheme, a pull request or an API field. Delivery (pull requests, a stack of branches) is another boundary: the
planner takes its decision for a card with open blockers from it (`Admission`) and does not know why a delivery
admits an open blocker.

A port is built by the tracker client (`planning_port(project)`) and has `access() -> Access`,
`epic(ref) -> [Member]` and `card(number) -> Card`; for the
owner's queue picker `epics()` -> `[{name, total, completed}]` and `open_cards()` -> `[{number, title, status}]`.
"""
from dataclasses import dataclass, field

from ..ports import tracker



def order(cards):
    """`([numbers in dependency order], [numbers caught in a cycle])` for `[{number, deps, order?}]`: a card after the
    cards that block it, ties by `order` (a creation time or a number; absent: the number), then by number; deps outside the list are the port's to check later, not an order constraint."""
    numbers = {c["number"] for c in cards}
    deps = {c["number"]: {d for d in c["deps"] if d in numbers} for c in cards}
    place = {}
    for c in cards:
        value = c.get("order")
        value = c["number"] if value is None else value
        place[c["number"]] = (0, value) if isinstance(value, str) else (1, value)
    done, out = set(), []
    while True:
        free = sorted((n for n in numbers - done if deps[n] <= done), key=lambda n: (place[n], n))
        if not free:
            break
        out.append(free[0])
        done.add(free[0])
    return out, sorted(numbers - done)


class PortError(Exception):
    """The project has no port, or a port cannot answer."""


@dataclass(frozen=True)
class Access:
    ok: bool
    reason: str | None = None       # "scope": the credential may not read cards


@dataclass(frozen=True)
class Admission:
    """The delivery's answer for a card the tracker side holds ready: `ok`, what it `prepared` for the start (opaque
    to the planner; None for nothing) or, when refused, its own `reason` (None: the card waits for its blockers)."""
    ok: bool
    prepared: object = None
    reason: str | None = None


@dataclass(frozen=True)
class Member:
    """A card of an epic: its number, the numbers that block it (anywhere in the repository) and the watched tags."""
    number: int
    blockers: tuple = ()
    tags: frozenset = frozenset()
    order: object = None            # the place among equals under the project's `queue.order_fallback`; None: the number


@dataclass(frozen=True)
class Blocker:
    number: int
    settled: bool                   # it no longer holds the card back: finished, or counted as such by its process


@dataclass(frozen=True)
class Card:
    number: int
    takeable: bool                  # open, prepared and free for the owner's process, blockers aside
    why: str | None = None          # when not takeable: "closed", "not-ready", "invalid-form", "owned", "inaccessible" or "batch-waiting"
    blockers: tuple = ()
    tags: frozenset = frozenset()
    title: str = ""                 # for the owner's messages


@dataclass(frozen=True)
class Wait:
    """Why a card is not started: skipped, busy (it has a run or a delivery of its own), failed (its last start
    failed and the owner was told), cycle, external-blocker, blocked (`cards` are the blockers) or the card's own reason (`Card.why`). `cards` are the card's open blockers."""
    kind: str
    cards: tuple = ()


@dataclass(frozen=True)
class Plan:
    order: list                     # the cards considered, in the order they are tried
    ready: list                     # of them, those that may start now
    waiting: dict                   # card number -> Wait, for every card that is not finished and not ready
    cycles: dict                    # epic name -> numbers caught in a cycle
    denied: str | None = None       # an `Access.reason`: nothing was read
    prepared: dict = field(default_factory=dict)    # ready card number -> what the delivery prepared for its start
    titles: dict = field(default_factory=dict)      # card number -> its title, for every card read
    finished: list = field(default_factory=list)    # card entries of the queue whose card is closed in the tracker


def build_port(project):
    """The planning port of a project, from the tracker its `tracker` name builds (tracker.py): the tracker client
    that can plan has a `planning_port(project)`; one that cannot has no plan to read."""
    client = tracker.build(project)
    make = getattr(client, "planning_port", None)
    if make is None:
        raise PortError(f"project {project.name}: its tracker has no planning port")
    return make(project)


class Free:
    """The default delivery: a card is admitted when nothing holds it."""

    def admit(self, number, held):
        return Admission(not held)


def plan(port, entries, delivery=Free(), skip=frozenset(), busy=frozenset(), failed=frozenset(),
         skip_tags=frozenset()):
    """The plan of one project's queue entries (controls.py): an epic gives its cards in dependency order, a card
    itself; a card listed twice is tried at its first place.

    `skip` (owner's cards) and `skip_tags` remove candidates, not their edges; `busy` are cards with a run or a
    delivery, `failed` those whose start failed; `delivery.admit(number, held)` decides a card whose blockers are open. Every card is read from the port once."""
    cards = {}

    def read(number):
        if number not in cards:
            cards[number] = port.card(number)
        return cards[number]

    access = port.access()
    if not access.ok:
        return Plan([], [], {}, {}, denied=access.reason)
    skip_tags = frozenset(skip_tags)
    members, tried, cycles, entry_of = {}, [], {}, {}
    for entry in entries:
        if entry["kind"] == "card":
            card = read(entry["number"])
            found = [Member(card.number, tuple(b.number for b in card.blockers), card.tags)]
            numbers, cycle = [card.number], []
        else:
            found = list(port.epic(entry["name"]))
            numbers, cycle = order([{"number": m.number, "deps": list(m.blockers), "order": m.order} for m in found])
            if cycle:
                cycles[entry["name"]] = cycle
        for member in found:
            members.setdefault(member.number, member)
            entry_of.setdefault(member.number, set()).update(m.number for m in found)
        tried += [n for n in numbers if n not in tried]
    waiting = {n: Wait("cycle") for cycle in cycles.values() for n in cycle}
    waiting.update({n: Wait("skipped") for n in members if n in skip or members[n].tags & skip_tags})
    tried = [n for n in tried if n not in waiting]
    ready, prepared = [], {}
    for number in tried:
        if number in busy or number in failed:
            waiting[number] = Wait("busy" if number in busy else "failed")
            continue
        card = read(number)
        if not card.takeable:
            if card.why != "closed":
                waiting[number] = Wait(card.why or "not-ready")
            continue
        held = tuple(sorted(b.number for b in card.blockers if not b.settled))
        admission = delivery.admit(number, held)
        outside = [n for n in held if n not in entry_of[number]]
        if admission.ok:
            ready.append(number)
            if admission.prepared is not None:
                prepared[number] = admission.prepared
        elif admission.reason:
            waiting[number] = Wait(admission.reason, held)
        elif outside:
            waiting[number] = Wait("external-blocker", tuple(outside))
        else:
            waiting[number] = Wait("blocked", held)
    titles = {number: card.title for number, card in cards.items() if card.title}
    finished = [entry["number"] for entry in entries if entry["kind"] == "card" and not read(entry["number"]).takeable
                and read(entry["number"]).why == "closed"]
    return Plan(tried, ready, dict(sorted(waiting.items())), cycles, prepared=prepared, titles=titles,
                finished=finished)
