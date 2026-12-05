"""The `Agent` port on the `claude` CLI: `claude -p --output-format stream-json`, one process per role (singlepane/engine/processes.py)."""
from .. import processes


def session_of(lines):
    """The session id of claude's stream: the last event that names one (every event of the run carries it)."""
    session = None
    for event in processes.json_events(lines):
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session = event["session_id"]
    return session


def connect(loaded, state=None):
    return processes.from_settings(loaded, "claude", session_of, state=state)
