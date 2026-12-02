"""A finished review task, recorded as one `review_round` event (design §4).

`singlepane hook board-done` is fired by Hermes on `kanban_task_completed` (and by the watch and the desktop to ask for
a sweep, with no payload). When the completed task went through review, the board's own record of it is the source:
`hermes kanban show <id> --json` gives the events (`review_requested`, `changes_requested`) and the runs (profile and
outcome). The row's `url` is `board:<task>`, so the hook firing again for the task leaves one row. With no store
bound the row waits in the outbox.
"""
from ..core import kanban_run
from ..retro import events
from . import owner_corrections

KIND = "review_round"
HOOK_EVENT = "kanban_task_completed"


def row(task, shown):
    """The payload of the task's review round, or None when the task never went to review."""
    log = shown.get("events") or []
    rounds = [e for e in log if e.get("kind") == "review_requested"]
    if not rounds:
        return None
    runs = shown.get("runs") or []
    writer = next((r.get("profile") for r in runs if r.get("outcome") == "review_requested"), None)
    reviewer = next((r.get("profile") for r in reversed(runs) if r.get("outcome") == "completed"), None)
    return {"task": task, "title": (shown.get("task") or {}).get("title"), "writer": writer, "reviewer": reviewer,
            "rounds": len(rounds), "changes_requested": sum(1 for e in log if e.get("kind") == "changes_requested")}


def record(payload, board=kanban_run.board_task):
    """Records the review round of the task `payload` says was completed. 0 always: a hook never fails its caller."""
    task = (payload.get("extra") or {}).get("task_id") if isinstance(payload, dict) else None
    if not task or payload.get("hook_event_name") != HOOK_EVENT:
        return 0
    try:
        payload_row = row(task, board(task))
    except (kanban_run.KanbanError, ValueError, OSError):     # a board that cannot be read records nothing
        return 0
    if payload_row:
        owner_corrections.bind_store()
        owner_corrections.unbound(lambda: events.record(KIND, "board", payload_row, url=f"board:{task}"))
    return 0
