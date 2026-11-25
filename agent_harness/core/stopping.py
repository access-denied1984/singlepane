"""Stop all and Start (the owner's buttons): Stop all blocks every board task that works or waits to work with the
owner's reason, and ends its worker process with its children (SIGTERM, then SIGKILL after a timeout); the work stays in its
branch. Start unblocks exactly those, unless someone blocked one again for another reason. The ids live in the controls (`stopped`).

`kanban(*args)` is `hermes kanban <args>` (list/show parsed from --json); the owner's reason keeps blocked_hook
from waking the orchestrator."""
from . import controls, workers

REASON = "Stopped by the owner: stop all; resume with Start"
LIVE = ("running", "ready", "review", "todo")


class WorkerAlive(Exception):
    """A worker process of a stopped task survived SIGKILL."""


def end_workers(kanban, task_id, say, grace):
    """Ends the worker processes of the task's latest run (the board is already blocked, so none respawns);
    prints what happened and the check; returns the pids still alive."""
    shown = kanban("show", task_id) or {}
    reports = workers.end(workers.task_pids(shown), grace=grace)
    if reports:
        say(workers.describe(task_id, reports, grace))
    alive = workers.survivors(reports)
    say(f"{task_id}: worker process STILL ALIVE: {' '.join(map(str, alive))}" if alive
        else f"{task_id}: no worker process alive")
    return alive


def stop_all(kanban, controls_path, say=lambda line: None, grace=workers.GRACE):
    """Blocks the live tasks, then ends their worker processes; returns their ids. Raises WorkerAlive after the
    stop is recorded when a process survived."""
    stopped = sorted(t["id"] for t in kanban("list") or [] if t.get("status") in LIVE)
    for task_id in stopped:
        kanban("block", task_id, REASON)
    known = controls.load(controls_path)["stopped"]
    controls.update(controls_path, stopped=[*known, *stopped])
    alive = {task_id: end_workers(kanban, task_id, say, grace) for task_id in stopped}
    alive = {task_id: pids for task_id, pids in alive.items() if pids}
    if alive:
        raise WorkerAlive("worker process still alive after SIGKILL: "
                          + "; ".join(f"{t} {' '.join(map(str, p))}" for t, p in alive.items()))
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
