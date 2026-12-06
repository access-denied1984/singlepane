"""What the daemon read last, per reference: `<state>/daemon/facts.json`.

Lists and reports (tasks, queue, inbox, report) are built from journals and this store, never from the tracker or the code host:
the daemon's poll reads the facts and the PR of a reference and keeps them (`Known.facts`, `Known.pr`, `Known.read_at`); the file
is written after each poll (atomically) and read at start, so a restart or a CLI without a daemon shows the same lists.
`{reference: Entry}` is the shape every reader takes; a reference with no entry (or an entry without facts) is `not read yet`.
"""
import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

from .journal import state_root
from .ports import Comment, Epic, Facts, Mention, Pr, Task, Thread

FILE = "facts.json"
NOT_READ = "not read yet"


@dataclass(frozen=True)
class Entry:
    facts: Facts | None
    pr: Pr | None
    read_at: float              # epoch seconds of the read; 0 when it never happened


def encode(entry):
    return {"facts": asdict(entry.facts) if entry.facts is not None else None,
            "pr": asdict(entry.pr) if entry.pr is not None else None, "read_at": entry.read_at}


def build(kind, found):
    """A dataclass `kind` from its JSON form: only the fields it has now (a file of an older engine still loads), lists as tuples."""
    names = {field.name for field in fields(kind)}
    return kind(**{key: tuple(value) if isinstance(value, list) else value for key, value in found.items() if key in names})


def decode_facts(found):
    found = dict(found)
    found["task"] = build(Task, found["task"]) if found.get("task") else None
    subject = found.get("subject")
    found["subject"] = (build(Task, subject) if "number" in subject else build(Epic, subject)) if subject else None
    found["mention"] = build(Mention, found["mention"]) if found.get("mention") else None
    found["threads"] = tuple(build(Thread, {**thread, "comments": tuple(build(Comment, c) for c in thread.get("comments", ()))})
                             for thread in found.get("threads", ()))
    for key in ("needs_work",):
        found[key] = tuple(tuple(item) for item in found.get(key, ()))
    return build(Facts, found)


def decode(found):
    return Entry(decode_facts(found["facts"]) if found.get("facts") else None,
                 build(Pr, found["pr"]) if found.get("pr") else None, float(found.get("read_at") or 0))


def path_of(state):
    return Path(state if state is not None else state_root()) / "daemon" / FILE


def load(state):
    """`{reference: Entry}` of the file; empty when there is none or it cannot be read (the next poll writes it again)."""
    try:
        text = json.loads(path_of(state).read_text())
        return {reference: decode(found) for reference, found in text.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def save(state, entries):
    """Write `{reference: Entry}` atomically: a reader never meets half of it."""
    path = path_of(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=FILE + ".")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump({reference: encode(entry) for reference, entry in sorted(entries.items())}, out)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def read_time(entries):
    """The latest read of `entries` as local time text, `never` when none."""
    latest = max((entry.read_at for entry in entries.values()), default=0)
    return datetime.fromtimestamp(latest).astimezone().strftime("%Y-%m-%d %H:%M:%S") if latest else "never"
