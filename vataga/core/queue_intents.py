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
        entry = {"kind": "card", "project": stored["project"], "number": stored["ref"]}
        if (stored.get("payload") or {}).get("origin") == queue_store.REACTION:
            entry["origin"] = queue_store.REACTION      # a reaction asked for the card: the project's `sources` do not drop it
        return entry
    return {"kind": "epic", "project": stored["project"], "name": stored["ref"]}


def ref_of(entry):
    return entry["number"] if entry["kind"] == "card" else entry["name"]


def load(store):
    """The owner's queue, in the owner's order."""
    return [as_entry(e) for e in store.intents()]


def _wanted(queue):
    entries = list(controls.check_queue(queue))
    return entries, [(STORED[e["kind"]], e["project"], ref_of(e), {"origin": e["origin"]} if "origin" in e else {})
                     for e in entries]


def save(store, queue, *, now):
    """Makes the owner's queue `queue` (validated like the desktop tab's change: `controls.check_queue`); a bad one
    writes nothing. Returns `(entries, before, written)`: the queue and the stored intents before and after the write
    (taken in one step, for `Store.restore_intents`)."""
    entries, wanted = _wanted(queue)
    before, written = store.swap_intents(wanted, now=now)
    return entries, before, written


def update(store, change, *, now):
    """Makes the owner's queue `change(queue)`, `queue` being read under the store's lock: a change that depends on the
    queue (an entry added behind another, a closed card taken out) does not overwrite what another process changed
    meanwhile. Returns the new queue."""
    out = []

    def edit(intents):
        entries, wanted = _wanted(change([as_entry(e) for e in intents]))
        out[:] = entries
        return wanted
    store.edit_intents(edit, now=now)
    return out


def drop(store, entry):
    return store.drop_intent(f"{STORED[entry['kind']]}:{entry['project']}:{ref_of(entry)}")
