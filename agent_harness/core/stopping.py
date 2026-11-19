"""Stop all and Start (the owner's buttons): Stop all blocks every board task that works or waits to work with the
owner's reason, so its worker ends after the current step and the work stays in its branch; Start unblocks exactly
those, unless someone blocked one again for another reason. The ids live in the controls (`stopped`).

`kanban(*args)` is `hermes kanban <args>` (list/show parsed from --json); the owner's reason keeps blocked_hook
from waking the orchestrator."""
from . import controls

REASON = "Stopped by the owner: stop all; resume with Start"
LIVE = ("running", "ready", "review", "todo")


def stop_all(kanban, controls_path):
    """Blocks the live tasks; returns their ids."""
    stopped = sorted(t["id"] for t in kanban("list") or [] if t.get("status") in LIVE)
    for task_id in stopped:
        kanban("block", task_id, REASON)
    known = controls.load(controls_path)["stopped"]
    controls.update(controls_path, stopped=[*known, *stopped])
    return stopped


def last_block_reason(shown):
    return next((e.get("payload", {}).get("reason") for e in reversed(shown.get("events") or [])
                 if e.get("kind") == "blocked"), None)


def resume(kanban, controls_path):
    """Unblocks the tasks Stop all blocked that are still blocked for that reason; returns their ids."""
    resumed = []
    for task_id in controls.load(controls_path)["stopped"]:
        shown = kanban("show", task_id)
        if shown and shown["task"].get("status") == "blocked" and last_block_reason(shown) == REASON:
            kanban("unblock", task_id)
            resumed.append(task_id)
    controls.update(controls_path, stopped=[])
    return resumed
