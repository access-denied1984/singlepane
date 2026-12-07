"""The rounds of a workflow: the entries since the last `ended`."""
from .vocabulary import CLEANUP, STOP, own

NOTHING = "nothing to do"       # the end of a workflow whose `starts_when` does not hold at its first round


def last_ended(journal) -> int:
    """The index of the last `ended` entry, -1 when there is none."""
    return max((i for i, e in enumerate(journal) if "ended" in e), default=-1)


def begun(entries, on_end: str | None = None) -> bool:
    """Whether a round has begun in `entries`: one of its own steps ran or asked (the engine's own `cleanup` after an `ended` is no round; `on_end` names the step to ignore instead)."""
    ignored = on_end if on_end is not None else own(CLEANUP)
    return any((e.get("step") or e.get("started") or e.get("asked") or e.get("aborted")) not in (None, ignored)
               for e in entries if "ended" not in e)


def stopping_of(entries):
    """The `stopping` entry of the owner's Stop that no stop action followed, else None."""
    for entry in reversed(entries):
        if entry.get("action") == STOP or "ended" in entry:
            return None
        if "stopping" in entry:
            return entry
    return None
