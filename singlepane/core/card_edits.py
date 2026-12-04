"""Writes the card edits of a role's result through the tracker port.

The edits are checked (`settings/card_edits.py`) before they get here. Each edit is written once: what was written is
kept in the run (`card_edits[<board task>]`, one entry per edit, after each write), so a pass that stops in the middle
(a tracker error) goes on from the next edit and never creates a card twice.

    narrow  -> `tracker.edit(card, body, title)`
    create  -> `tracker.create(title, body, labels=, blocked_by=)`, then the queue (`place`)
    link    -> `tracker.block(blocker, card)` for each blocker
    close   -> `tracker.close(card, reason)`

A `create` that names no `blocked_by` takes the project's `card_edits.blocked_by` (`current`: the card of the run),
one that names no `queue` takes `card_edits.queue`.
"""
from ..ports.tracker import close_reason


class CardEditsError(Exception):
    pass


def resolved(project, edit, current):
    """A `create` with its `blocked_by` and `queue` filled in from the project's settings."""
    settings = project.workflow.card_edits
    blocked_by = edit["blocked_by"] if "blocked_by" in edit else ([current] if settings.blocked_by == "current" else [])
    return {**edit, "blocked_by": list(blocked_by), "queue": edit.get("queue", settings.queue)}


def apply(project, tracker, place, edits, current, written, save):
    """Writes `edits` in order. `written` is the list of the edits already written (their results); `save(written)`
    stores it after each write. `place(project, number, queue, current)` queues a created card. Returns the results."""
    written = list(written)
    for index, edit in enumerate(edits):
        if index < len(written):
            continue
        op = edit["op"]
        if op == "narrow":
            tracker.edit(edit["card"], body=edit["body"], title=edit.get("title"))
            result = {"op": op, "card": edit["card"]}
        elif op == "create":
            full = resolved(project, edit, current)
            number = tracker.create(full["title"], full["body"], labels=tuple(full.get("labels", ())),
                                    blocked_by=tuple(full["blocked_by"]))
            result = {"op": op, "card": number, "queue": full["queue"], "queued": False}
        elif op == "link":
            for blocker in edit["blocked_by"]:
                tracker.block(blocker, edit["card"])
            result = {"op": op, "card": edit["card"]}
        else:
            tracker.close(edit["card"], close_reason(edit["reason"]))
            result = {"op": op, "card": edit["card"]}
        written.append(result)
        save(written)
    for index, result in enumerate(written):        # the queue after the writes: a failed placement is tried again
        if result["op"] == "create" and not result["queued"]:
            if place is not None:
                place(project.name, result["card"], result["queue"], current)
            written[index] = {**result, "queued": True}
            save(written)
    return written
