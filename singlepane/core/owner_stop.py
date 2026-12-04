"""The owner's Stop and Start on the settings, and the leftovers of the removed Stop all.

Stop sets `[queue] intake = off` in the machine file and Start sets it back to `on`: the machine's `[defaults.workflow.queue]`
and each `[projects.<name>.workflow.queue]` of the machine file that sets `intake` itself. The edit keeps every other line
and is read back through a fresh load; a read that differs puts the old text back. What running work does is the project's
`stop.running` (cli.py ends the runs through the single-card stop, `workers.end_task`).

Stop all blocked board tasks with `REASON` and kept their ids in the controls (`stopped`). `unblock_leftovers` unblocks
those still blocked for that reason once and drops the field.
"""
import json
import re
from pathlib import Path

from . import controls, controls_migration

REASON = "Stopped by the owner: stop all; resume with Start"   # what the removed Stop all blocked its tasks with
DEFAULTS_QUEUE = "defaults.workflow.queue"
HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")
PROJECT_QUEUE = re.compile(r'^projects\.(?:[A-Za-z0-9_-]+|"[^"]+")\.workflow\.queue$')
KEY = re.compile(r"^\s*intake\s*=")


class IntakeError(Exception):
    pass


def set_text(text, value):
    """`text` with `intake = "<value>"` in each queue table that sets it and in the machine's defaults table (made when
    missing)."""
    lines, table, seen = text.splitlines(keepends=True), None, False
    for at, line in enumerate(lines):
        header = HEADER.match(line.rstrip("\n"))
        if header:
            table = re.sub(r"\s+", "", header.group(1))
        elif table and KEY.match(line) and (table == DEFAULTS_QUEUE or PROJECT_QUEUE.match(table)):
            lines[at] = f'intake = "{value}"\n'
            seen = seen or table == DEFAULTS_QUEUE
    text = "".join(lines)
    return text if seen else controls_migration.set_key(text, DEFAULTS_QUEUE, "intake", value)


def set_intake(machine_path, value):
    """Writes `intake = <value>` (`on` or `off`) into the machine file; returns the projects whose effective intake is
    still another value afterwards (their own settings in the config repository win over the machine file's defaults)."""
    from ..settings import config
    if value not in ("on", "off"):
        raise IntakeError(f"intake is on or off, not {value!r}")
    path = Path(machine_path).expanduser()
    before = path.read_bytes()
    controls_migration.replace(path, set_text(before.decode(), value).encode())
    try:
        machine = config.load(path)
        wrong = [name for name, project in machine.projects.items() if project.workflow.queue.intake != value]
        if machine.workflow.queue.intake != value:
            raise IntakeError(f"the machine's intake is {machine.workflow.queue.intake!r} after the write")
    except Exception:
        controls_migration.replace(path, before)
        raise
    return wrong


def end_running(kanban, task_ids, say, grace, kill_wait):
    """Ends the worker processes of the given board tasks through the single-card stop; returns what is still alive as
    `{task: [pids]}`."""
    from . import workers
    alive = {}
    for task_id in task_ids:
        left = workers.end_task(kanban("show", task_id), task_id, say, grace, kill_wait)
        if left:
            alive[task_id] = left
    return alive


def last_block_reason(shown):
    return next((e.get("payload", {}).get("reason") for e in reversed(shown.get("events") or [])
                 if e.get("kind") == "blocked"), None)


def unblock_leftovers(kanban, controls_file):
    """Unblocks once the tasks still blocked by Stop all and drops the `stopped` field of the controls; returns the ids
    unblocked. A task the board cannot be asked about stays in the field for the next pass."""
    path = Path(controls_file)
    ids = controls.leftover_stopped(path)
    if ids is None:
        return []
    resumed, kept = [], []
    for task_id in ids:        # the board calls run outside the controls lock
        try:
            shown = kanban("show", task_id)
            if shown and shown["task"].get("status") == "blocked" and last_block_reason(shown) == REASON:
                kanban("unblock", task_id)
                resumed.append(task_id)
        except Exception:
            kept.append(task_id)
    with controls.locked(path):      # the lock every controls write takes, and the file read again: no queue change is lost
        try:
            stored = json.loads(path.read_text())
        except (OSError, ValueError):
            return resumed
        if not isinstance(stored, dict):
            return resumed
        stored.pop("stopped", None)
        if kept:
            stored["stopped"] = kept
        controls_migration.replace(path, json.dumps(stored, ensure_ascii=False, indent=2).encode())
    return resumed
