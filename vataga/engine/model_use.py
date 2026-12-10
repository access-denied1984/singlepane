"""Run counts of a provider from the journals on this machine: agent starts in a window, and starts still without a result.

An agent start is `{"started": step, "runs": "agent", "model": "<provider>:<name>", "at": ...}`; its result is a later
`{"step": step, ...}` of the same journal.
"""
from datetime import datetime, timedelta

from . import entries as entries_module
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
        for entry in _read(journal):
            if "started" in entry and _of(entry, provider) and datetime.fromisoformat(entry["at"]) >= since:
                count += 1
    return count


def _read(journal):
    """The entries of a journal; one unreadable journal counts as empty, it must not fail a choice."""
    try:
        return journal.read()
    except ValueError:
        return []


def running(root, provider):
    """Agent starts of `provider` neither finished nor aborted, over every journal; keyed by (step, token) as `run.unfinished` does."""
    count = 0
    for repository, name in Journal.all(root):
        open_ = {}
        for entry in _read(Journal(repository, name, root)):
            token = entries_module.token_of(entry)
            if "started" in entry:
                if entry.get("runs") == "agent":
                    open_[(entry["started"], token)] = entry
                else:
                    open_.pop((entry["started"], token), None)
            elif isinstance(entry.get("aborted"), list):
                for key in [key for key in open_ if key[0] in entry["aborted"]]:
                    del open_[key]
            elif entry.get("step") or entry.get("aborted"):
                open_.pop((entry.get("step") or entry.get("aborted"), token), None)
        count += sum(1 for entry in open_.values() if _of(entry, provider))
    return count
