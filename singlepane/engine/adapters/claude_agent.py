"""The `Agent` port on the `claude` CLI: `claude -p --output-format stream-json`, one process per role (singlepane/engine/processes.py)."""
from .. import processes


def session_of(lines):
    """The session id of claude's stream: the last event that names one (every event of the run carries it)."""
    session = None
    for event in processes.json_events(lines):
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session = event["session_id"]
    return session


def usage_of(lines):
    """The tokens of the last `result` event with `usage`; thinking tokens are already inside `output`, so `reasoning` is only a part of it."""
    usage = None
    for event in processes.json_events(lines):
        if event.get("type") == "result" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
    if usage is None:
        return None
    details = usage.get("output_tokens_details")
    return {"input": processes.count(usage.get("input_tokens")), "output": processes.count(usage.get("output_tokens")),
            "cache_read": processes.count(usage.get("cache_read_input_tokens")),
            "cache_write": processes.count(usage.get("cache_creation_input_tokens")),
            "reasoning": processes.count(details.get("thinking_tokens") if isinstance(details, dict) else None)}


def connect(loaded, state=None):
    return processes.from_settings(loaded, "claude", session_of, usage_of, state=state)
