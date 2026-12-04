"""Where a card a role created goes in the owner's queue (`controls.json`): behind the card of the run, at the end, or
nowhere (`card_edits.queue`)."""
from . import controls

PLACEMENTS = ("after_current", "end", "none")


def place(controls_path, project, number, placement, current):
    """Queues card `number` of `project` as `placement` says. `after_current`: right behind the queue entry of card
    `current`, at the end when that card is not queued. A card the queue lists already keeps its place."""
    if placement not in PLACEMENTS:
        raise controls.ControlsError(f"a card is placed as one of {', '.join(PLACEMENTS)}, not {placement!r}")
    if placement == "none":
        return
    queue = controls.load(controls_path)["queue"]
    if any(e["kind"] == "card" and e["project"] == project and e["number"] == number for e in queue):
        return
    entry = {"kind": "card", "project": project, "number": number}
    at = next((i + 1 for i, e in enumerate(queue)
               if placement == "after_current" and e["kind"] == "card" and e["project"] == project
               and e["number"] == current), len(queue))
    controls.update(controls_path, queue=[*queue[:at], entry, *queue[at:]])
