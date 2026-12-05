"""The `Agent` port on the `codex` CLI: `codex exec --json`, one process per role (singlepane/engine/processes.py)."""
from .. import processes


def session_of(lines):
    """The thread id of the `thread.started` event of codex's JSON lines: the id `codex exec resume` takes."""
    for event in processes.json_events(lines):
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"]:
            return event["thread_id"]
    return None


def connect(loaded, state=None):
    return processes.from_settings(loaded, "codex", session_of, state=state)
