"""Stop all and Start (the owner's buttons): Stop all blocks every board task that works or waits to work with the
owner's reason, and ends its worker process with its children (SIGTERM, then SIGKILL after a timeout); the work stays in its
branch. Start unblocks exactly those, unless someone blocked one again for another reason. The ids live in the controls (`stopped`).

`kanban(*args)` is `hermes kanban <args>` (list/show parsed from --json); the owner's reason keeps blocked_hook
from waking the orchestrator."""
from . import controls, workers

REASON = "Stopped by the owner: stop all; resume with Start"
LIVE = ("running", "ready", "review", "todo")
BLOCKABLE = ("running", "ready")   # the board blocks only these; review and todo hold no worker of a live run


class WorkerAlive(Exception):
    """A block was refused or a worker process of a stopped task survived SIGKILL; the rest of the stop was done."""


def end_workers(kanban, task_id, say, grace, kill_wait):
    """Ends the worker processes of the task's latest run; returns the pids still alive."""
    return workers.end_task(kanban("show", task_id), task_id, say, grace, kill_wait)


def stop_all(kanban, controls_path, say=lambda line: None, *, grace, kill_wait):
    """Blocks the tasks the board lets block, then ends the worker processes of every live task, whatever happened
    to its block; returns the ids blocked. Raises WorkerAlive after the stop is recorded when a block was refused
    or a process survived SIGKILL."""
    statuses = {t["id"]: t.get("status") for t in kanban("list") or []}
    live = sorted(i for i, status in statuses.items() if status in LIVE)
    stopped, problems = [], []
    for task_id in live:
        if statuses[task_id] not in BLOCKABLE:
            continue
        try:
            kanban("block", task_id, REASON)
            stopped.append(task_id)
        except Exception as error:   # the board refused: its worker must still end
            problems.append(f"{task_id} not blocked: {error}")
    known = controls.load(controls_path)["stopped"]
    controls.update(controls_path, stopped=[*known, *stopped])
    for task_id in live:
        try:
            alive = end_workers(kanban, task_id, say, grace, kill_wait)
        except Exception as error:
            problems.append(f"{task_id} workers not checked: {error}")
            continue
        if alive:
            problems.append(f"{task_id} worker process still alive after SIGKILL: {' '.join(map(str, alive))}")
    if problems:
        raise WorkerAlive("; ".join(problems))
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
