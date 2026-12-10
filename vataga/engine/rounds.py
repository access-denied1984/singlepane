"""The rounds of a workflow: the entries since the last `ended`, or since the owner's `restart` of a stopped task (the old rounds stay in
the journal, behind the boundary)."""
from .vocabulary import STOP

NOTHING = "nothing to do"       # the end of a workflow whose `starts_when` does not hold at its first round


def restarts(entry) -> bool:
    """Whether `entry` is the owner's restart: the round it follows is closed, a new one begins after it."""
    return isinstance(entry, dict) and entry.get("restart") is True


def last_ended(journal) -> int:
    """The index of the last entry that closes a round (`ended`, or the owner's `restart`), -1 when there is none."""
    return max((i for i, e in enumerate(journal) if "ended" in e or restarts(e)), default=-1)


def rounds_closed(journal) -> int:
    """How many rounds the journal has closed (the marker of a post counts them)."""
    return sum("ended" in e or restarts(e) for e in journal)


def restart_cut(journal) -> int:
    """The index of the first entry after the last restart (0 when there is none): nothing before it belongs to the round now."""
    return max((i for i, e in enumerate(journal) if restarts(e)), default=-1) + 1


def stopped_round(journal, on_end: str) -> bool:
    """Whether the last round ended by the owner's stop: the round after the last restart holds the stop action and no round has begun since."""
    entries = journal[restart_cut(journal):]
    stop = max((i for i, e in enumerate(entries) if e.get("action") == STOP), default=-1)
    return stop >= 0 and not begun(entries[stop + 1:], on_end or None)


def begun(entries, on_end: str) -> bool:
    """Whether a round has begun in `entries`: one of its own steps ran or asked (the workflow's `on_end` action after an `ended` is no round)."""
    return any((e.get("step") or e.get("started") or e.get("asked") or e.get("aborted")) not in (None, on_end)
               for e in entries if "ended" not in e)


def stopping_of(entries):
    """The `stopping` entry of the owner's Stop that no stop action followed, else None."""
    for entry in reversed(entries):
        if entry.get("action") == STOP or "ended" in entry:
            return None
        if "stopping" in entry:
            return entry
    return None
