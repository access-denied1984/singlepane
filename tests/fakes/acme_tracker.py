"""`acme`, a neutral tracker for the tests that are not about one real tracker.

Registered by the tests that need it (the `acme_tracker` fixture of conftest.py). It keeps cards, blockers and
notifications in memory and offers the planning port of `singlepane.core.planning` over them.
"""
from collections import Counter

from singlepane.core.planning import Access, Blocker, Card, Member
from singlepane.ports import tracker

NAME = "acme"

# number: (state, assigned to me, [numbers that block it], labels); `to-do` cards may be taken
GRAPH = {2: ("to-do", True, [], []), 3: ("to-do", True, [2], []), 4: ("to-do", True, [9], []),
         5: ("to-do", True, [], []), 6: ("to-do", True, [], []), 7: ("to-do", True, [8], []),
         8: ("to-do", True, [7], []), 9: ("to-do", True, [], []), 10: ("backlog", True, [], []),
         11: ("to-do", False, [], []), 12: ("to-do", True, [], ["frontend"]),
         13: ("done", True, [], []), 14: ("to-do", True, [13], [])}
EPIC = [2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14]


class AcmePort:
    """The planning port over an in-memory graph; `reads` counts how often each card was asked for."""

    def __init__(self, deny=None, watch=(), settled=()):
        self.deny, self.watch, self.settled = deny, tuple(watch), frozenset(settled)
        self.reads = Counter()          # (call, card number) -> how many times the tracker was asked
        self.cards = {number: (state, mine, list(blockers), list(labels))
                      for number, (state, mine, blockers, labels) in GRAPH.items()}
        self.epic_members = list(EPIC)
        self.epic_rows = [{"name": "E", "total": len(EPIC), "completed": 1}]
        self.card_rows = [{"number": 2, "title": "Card 2", "status": "to-do"}]

    def access(self):
        if self.deny:
            return Access(False, "scope")
        return Access(True)

    def tagged(self, number):
        return frozenset(name for name in self.watch if name in self.cards[number][3])

    def epic(self, ref):
        assert ref == "E"
        return [Member(n, tuple(d for d in self.cards[n][2] if d in self.epic_members), self.tagged(n))
                for n in self.epic_members]

    def card(self, number):
        self.reads["card", number] += 1
        state, mine, blockers, _ = self.cards[number]
        title = f"Card {number}"
        if state == "done":
            return Card(number, False, "closed", title=title)
        if state != "to-do":
            return Card(number, False, "not-ready", title=title)
        if not mine:
            return Card(number, False, "owned", title=title)
        return Card(number, True, None,
                    tuple(Blocker(b, self.cards[b][0] == "done" or self.cards[b][0] in self.settled) for b in blockers),
                    self.tagged(number), title)

    def epics(self):
        return self.epic_rows

    def open_cards(self):
        return self.card_rows


class Acme:
    """The client of an `acme` project: notifications from a list, a planning port over the graph."""

    def __init__(self, project, events=(), port=None):
        self.project, self.events, self.port = project, list(events), port

    def notifications(self):
        return list(self.events)

    def issue(self, number):
        if self.port:
            self.port.reads["issue", number] += 1
        return {"number": number, "title": f"Card {number}", "body": "", "state": "open"}

    def planning_port(self, project):
        return self.port or AcmePort()


def register():
    """Registers `acme`; returns the function to undo it."""
    tracker.FACTORIES[NAME] = lambda project: Acme(project)
    return lambda: tracker.FACTORIES.pop(NAME, None)
