"""Queue sources: what finds work and adds it to the work queue (queue_store.py) as typed entries.

A source has one method, `detect()`, that returns the `Detection`s it sees now. `feed` adds them through the queue
store, which keeps one entry per id (`kind:project:ref`), so a source may report the same work on every pass. A source
never decides what starts, in which order or how many at once: that is the queue rule's. A new source is one object
with `detect()`; the store's kind registry names the kinds it may add.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Detection:
    kind: str
    project: str
    ref: object
    payload: dict = field(default_factory=dict)


class PrFixSource:
    """The pull requests of one project that need a fix; `numbers()` is the project's detection (item_collection)."""

    def __init__(self, project, numbers):
        self.project = project
        self.numbers = numbers

    def detect(self):
        return [Detection("pr_fix", self.project, number) for number in self.numbers()]


class ControlsSource:
    """The cards and epics of the owner's queue in `controls.json` (`controls.load(...)["queue"]`)."""

    def __init__(self, queue):
        self.queue = queue

    def detect(self):
        found = []
        for entry in self.queue:
            if entry["kind"] == "card":
                found.append(Detection("card", entry["project"], entry["number"]))
            elif entry["kind"] == "epic":
                found.append(Detection("epic", entry["project"], entry["name"]))
        return found


def feed(store, sources, *, now):
    """Adds what the sources detect to the queue; the entries that were new, in detection order."""
    added = []
    for source in sources:
        for found in source.detect():
            entry = store.add(found.kind, found.project, found.ref, found.payload, now=now)
            if entry is not None:
                added.append(entry)
    return added
