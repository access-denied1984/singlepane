"""The owner's queue intents (`card N`, `epic NAME`) as the queue store keeps them (`card_intent`, `epic_intent`
entries, core/queue_store.py), and in the shape the planner reads them: `{"kind": "card", "project", "number"}` or
`{"kind": "epic", "project", "name"}`, in the owner's order. Every reader of the queue takes it from here; the controls
file keeps none.
"""
import time
from pathlib import Path

from . import controls, queue_store

STORED = {"card": "card_intent", "epic": "epic_intent"}      # the owner's kind -> the store's kind
OWNED = {stored: kind for kind, stored in STORED.items()}


def of_machine(controls_file):
    """The store beside the controls file (both sit beside the machine file). A queue an earlier migration left in it
    as startable entries becomes intents on the first open (controls_migration.upgrade)."""
    from . import controls_migration
    store = queue_store.Store(queue_store.path_of(controls_file))
    controls_migration.upgrade(Path(controls_file).parent, store, now=time.time())
    return store


def as_entry(stored):
    if OWNED[stored["kind"]] == "card":
        return {"kind": "card", "project": stored["project"], "number": stored["ref"]}
    return {"kind": "epic", "project": stored["project"], "name": stored["ref"]}


def ref_of(entry):
    return entry["number"] if entry["kind"] == "card" else entry["name"]


def load(store):
    """The owner's queue, in the owner's order."""
    return [as_entry(e) for e in store.intents()]


def save(store, queue, *, now):
    """Makes the owner's queue `queue` (validated like the desktop tab's change: `controls.check_queue`); a bad one
    writes nothing. Returns `(entries, before, written)`: the queue and the stored intents before and after the write
    (taken in one step, for `Store.restore_intents`)."""
    entries = list(controls.check_queue(queue))
    before, written = store.swap_intents([(STORED[e["kind"]], e["project"], ref_of(e)) for e in entries], now=now)
    return entries, before, written


def drop(store, entry):
    return store.drop_intent(f"{STORED[entry['kind']]}:{entry['project']}:{ref_of(entry)}")
