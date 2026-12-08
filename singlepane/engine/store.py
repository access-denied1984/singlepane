"""What the daemon read last, per reference: `<state>/daemon/facts.json`.

Lists and reports (tasks, queue, inbox, report) are built from journals and this store, never from the tracker or the code host:
the daemon's poll reads the facts and the PR of a reference and keeps them (`Known.facts`, `Known.pr`, `Known.read_at`); the file
is written after each poll (atomically) and read at start, so a restart or a CLI without a daemon shows the same lists.
`{reference: Entry}` is the shape every reader takes; a reference with no entry (or an entry without facts) is `not read yet`
(a task row only when the stored lists have no title for it either, `daemon.stored_title`).

The file is `{"version": 2, "references": {reference: Entry}, "epics": {reference: EpicEntry}, "tasks": {reference: Listed}, "queues": {repository: QueueTree}}`
(`queues` is optional: a file without it loads with no trees); a file with no
`version` is the flat `{reference: Entry}` of the first engine and loads with no epics, no tasks and no trees. An entry that cannot be decoded is
dropped alone. `EpicEntry` is the snapshot of an epic of the queue (its members, their order, when it was first and last read): lists and
reports read only it.
"""
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from .journal import state_root
from .ports import Comment, Epic, Facts, Mention, Pr, Task, Thread

FILE = "facts.json"
VERSION = 2
NOT_READ = "not read yet"


@dataclass(frozen=True)
class Entry:
    facts: Facts | None
    pr: Pr | None
    read_at: float              # epoch seconds of the read; 0 when it never happened


@dataclass(frozen=True)
class Member:
    state: str                  # open | closed
    title: str
    first_seen: str             # ISO time the daemon first saw it in the epic


@dataclass(frozen=True)
class EpicEntry:
    id: str                     # the tracker's id of the epic
    title: str
    members: dict               # task number -> Member, every member of the epic, open or closed
    order: tuple                # the members' numbers in `works_on.dependency_order`
    read_at: float              # epoch seconds of the last full read
    first_read: str             # ISO time of the first full read; later reads never change it

    def progress(self):
        """`done 2, all 7`: the closed members and all of them."""
        return f"done {sum(m.state == 'closed' for m in self.members.values())}, all {len(self.members)}"


@dataclass(frozen=True)
class Listed:
    title: str
    labels: tuple               # the label names as last read
    created: str                # ISO creation time as the tracker gave it
    first_listed: str           # ISO time the engine first saw the task in a queue list or an epic
    last_listed: str            # ISO time of the last read that listed it; stops moving when the task leaves the list


@dataclass(frozen=True)
class Node:
    number: int
    title: str
    state: str                  # open | closed
    labels: tuple
    updated: str                # updated_at of the row
    open_blockers: int | None   # from the row; None when the tracker gives no count
    blockers_total: int | None  # from the row; changes when an edge is added or removed
    blockers: tuple | None      # numbers of open blockers as last read; None = not read yet
    members: tuple = ()         # an epic's member numbers in the tracker's order; () for a task
    outside: bool = False       # a blocker that is neither an entry nor a member: kept only for its state
    epic: bool = False          # an epic, whatever its members: an epic whose members are all gone has none


@dataclass(frozen=True)
class QueueTree:
    entries: tuple              # root entry numbers in queue order
    nodes: dict                 # number -> Node
    read_at: float              # epoch seconds of the last full rebuild
    unnamed: tuple = ()         # `queue.take = "order"`: (reference, title) of the cards of the queue status the order does not name
    unresolved: tuple = ()      # the same: (reference, reason) of the names that resolve to nothing


@dataclass(frozen=True)
class Stored:
    references: dict = field(default_factory=dict)     # reference -> Entry
    epics: dict = field(default_factory=dict)          # reference of an epic -> EpicEntry
    tasks: dict = field(default_factory=dict)          # reference -> Listed: every task a queue list or an epic read showed; never pruned
    queues: dict = field(default_factory=dict)         # repository -> QueueTree


def encode_epic(entry):
    return {"id": entry.id, "title": entry.title, "members": {str(n): asdict(m) for n, m in entry.members.items()},
            "order": list(entry.order), "read_at": entry.read_at, "first_read": entry.first_read}


def encode_tree(tree):
    return {"entries": list(tree.entries), "nodes": {str(n): asdict(node) for n, node in tree.nodes.items()}, "read_at": tree.read_at,
            "unnamed": [list(one) for one in tree.unnamed], "unresolved": [list(one) for one in tree.unresolved]}


def decode_tree(found):
    return QueueTree(tuple(int(n) for n in found["entries"]), {int(n): build(Node, node) for n, node in found["nodes"].items()},
                     float(found["read_at"]), tuple(tuple(one) for one in found.get("unnamed", ())),
                     tuple(tuple(one) for one in found.get("unresolved", ())))


def decode_listed(found):
    return Listed(str(found["title"]), tuple(str(label) for label in found["labels"]), str(found["created"]),
                  str(found["first_listed"]), str(found["last_listed"]))


def decode_epic(found):
    return EpicEntry(str(found["id"]), str(found["title"]), {int(n): build(Member, m) for n, m in found["members"].items()},
                     tuple(int(n) for n in found["order"]), float(found["read_at"]), str(found["first_read"]))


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


def decoded(found, how, log):
    """`{reference: how(item)}` of the items that decode; each one that does not is dropped alone, with one log line."""
    kept = {}
    for reference, item in (found if isinstance(found, dict) else {}).items():
        try:
            kept[reference] = how(item)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            log(f"engine: facts.json: the entry {reference} was dropped: {error!r}")
    return kept


def load(state, log=print):
    """`Stored` of the file; empty when there is none or it cannot be read (the next poll writes it again)."""
    try:
        text = json.loads(path_of(state).read_text())
    except (OSError, ValueError):
        return Stored()
    if not isinstance(text, dict):
        return Stored()
    if "version" not in text:
        return Stored(decoded(text, decode, log))
    return Stored(decoded(text.get("references"), decode, log), decoded(text.get("epics"), decode_epic, log),
                  decoded(text.get("tasks"), decode_listed, log), decoded(text.get("queues"), decode_tree, log))


def save(state, stored):
    """Write `Stored` (version 2) atomically: a reader never meets half of it."""
    path = path_of(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=FILE + ".")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump({"version": VERSION,
                       "references": {reference: encode(entry) for reference, entry in sorted(stored.references.items())},
                       "epics": {reference: encode_epic(entry) for reference, entry in sorted(stored.epics.items())},
                       "tasks": {reference: asdict(entry) for reference, entry in sorted(stored.tasks.items())},
                       "queues": {repository: encode_tree(tree) for repository, tree in sorted(stored.queues.items())}}, out)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def read_time(entries):
    """The latest read of `entries` as local time text, `never` when none."""
    latest = max((entry.read_at for entry in entries.values()), default=0)
    return datetime.fromtimestamp(latest).astimezone().strftime("%Y-%m-%d %H:%M:%S") if latest else "never"
