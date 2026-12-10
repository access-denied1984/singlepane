"""Run counts of a provider from the journals on this machine: agent starts in a window, and starts still without a result.

An agent start is `{"started": step, "runs": "agent", "model": "<provider>:<name>", "at": ...}`; its result is a later
`{"step": step, ...}` of the same journal.
"""
from datetime import datetime, timedelta

from .journal import Journal


def _of(entry, provider):
    return entry.get("runs") == "agent" and str(entry.get("model", "")).startswith(f"{provider}:")


def started(root, provider, hours, now_):
    """Agent starts of `provider` recorded in the last `hours` before `now_`; a journal not modified inside the window is not opened."""
    since = now_ - timedelta(hours=hours)
    count = 0
    for repository, name in Journal.all(root):
        journal = Journal(repository, name, root)
        try:
            if journal.path.stat().st_mtime < since.timestamp():
                continue
        except FileNotFoundError:
            continue
        for entry in journal.read():
            if "started" in entry and _of(entry, provider) and datetime.fromisoformat(entry["at"]) >= since:
                count += 1
    return count


def running(root, provider):
    """Agent starts of `provider` with no later result of the same step, over every journal."""
    count = 0
    for repository, name in Journal.all(root):
        open_ = {}
        for entry in Journal(repository, name, root).read():
            if "started" in entry:
                if entry.get("runs") == "agent":
                    open_[entry["started"]] = entry
            elif "step" in entry:
                open_.pop(entry["step"], None)
        count += sum(1 for entry in open_.values() if _of(entry, provider))
    return count
