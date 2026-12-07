"""The `Agent` port on the `codex` CLI: `codex exec --json`, one process per role (singlepane/engine/processes.py)."""
from .. import processes


def session_of(lines):
    """The thread id of the `thread.started` event of codex's JSON lines: the id `codex exec resume` takes."""
    for event in processes.json_events(lines):
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"]:
            return event["thread_id"]
    return None


def usage_of(lines):
    """The tokens summed over the `turn.completed` events; cached input is not input, reasoning is part of output and is not added to it."""
    total, seen = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}, False
    for event in processes.json_events(lines):
        usage = event.get("usage")
        if event.get("type") != "turn.completed" or not isinstance(usage, dict):
            continue
        seen = True
        cached = processes.count(usage.get("cached_input_tokens"))
        total["input"] += max(processes.count(usage.get("input_tokens")) - cached, 0)
        total["cache_read"] += cached
        total["cache_write"] += processes.count(usage.get("cache_write_input_tokens"))
        total["output"] += processes.count(usage.get("output_tokens"))
        total["reasoning"] += processes.count(usage.get("reasoning_output_tokens"))
    return total if seen else None


def connect(loaded, state=None):
    return processes.from_settings(loaded, "codex", session_of, usage_of, state=state)
