"""Where a card a role created goes in the owner's queue (the queue store): behind the card of the run, at the end, or
nowhere (`card_edits.queue`)."""
import time

from . import controls, queue_intents

PLACEMENTS = ("after_current", "end", "none")


def place(controls_path, project, number, placement, current):
    """Queues card `number` of `project` as `placement` says. `after_current`: right behind the queue entry of card
    `current`, at the end when that card is not queued. A card the queue lists already keeps its place."""
    if placement not in PLACEMENTS:
        raise controls.ControlsError(f"a card is placed as one of {', '.join(PLACEMENTS)}, not {placement!r}")
    if placement == "none":
        return
    store = queue_intents.of_machine(controls_path)
    entry = {"kind": "card", "project": project, "number": number}

    def inserted(queue):      # read under the store's lock, so a parallel enqueue or place is not overwritten
        if any(e["kind"] == "card" and e["project"] == project and e["number"] == number for e in queue):
            return queue
        at = next((i + 1 for i, e in enumerate(queue)
                   if placement == "after_current" and e["kind"] == "card" and e["project"] == project
                   and e["number"] == current), len(queue))
        return [*queue[:at], entry, *queue[at:]]
    queue_intents.update(store, inserted, now=time.time())
