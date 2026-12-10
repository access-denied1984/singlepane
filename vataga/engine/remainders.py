"""Remainders (B2): work a role says is left over - outside the task it is working on - entered once as a reference of its own workflow.

A remainder is a record (the text, the task whose role gave it, that task's epic when it was entered) and a marker: the first 12 hex digits of the
sha256 of the task and the text, spacing ignored. The marker is the id of the remainder's journal `<prefix><marker>`, so the same remainder of the same
task is never entered twice: the journal is made once, under its lock, and holds the record in its second entry (the first names the workflow).
The workflow is the enabled one that `works_on` remainders; the daemon finds its journals through the source `remainders`.
"""
import hashlib
from dataclasses import asdict, dataclass

from . import refs
from .journal import Journal

WORKS_ON = "remainder"
SOURCE = "remainders"


@dataclass(frozen=True)
class Remainder:
    text: str               # one or more lines, stripped, not empty
    task: int               # the task whose role gave it
    epic: str | None        # the epic of `task` when it was entered; None: no epic
    epic_read: bool = True  # False when that read failed: `origin_epic` stays None, so `add tasks` reads it then


def normal(text):
    return " ".join(str(text).split())


def marker(r):
    """What names a remainder: the same task and the same text (spacing aside) are the same remainder."""
    return hashlib.sha256(f"{r.task}\n{normal(r.text)}".encode()).hexdigest()[:12]


def workflow_of(loaded, repository):
    """The enabled workflow that works on remainders; ValueError when there is none."""
    for name in refs.enabled(loaded, repository):
        if loaded.workflow_value(repository, name, "works_on") == WORKS_ON:
            return name
    raise ValueError(f"{repository} runs no workflow with works_on = \"remainder\": a remainder has nowhere to go")


def enter(engine, r):
    """`(Ref, entered)`: the remainder's journal, made now (`entered`) or there already."""
    loaded, repository = engine.loaded, engine.repository
    name = workflow_of(loaded, repository)
    prefix = loaded.workflow_value(repository, name, "prefix") or ""
    ref = refs.of_name(loaded, repository, f"{prefix}{marker(r)}")
    if ref.workflow != name:
        raise ValueError(f"the reference {ref.text()} belongs to {ref.workflow}, not to {name}: give the workflows distinct prefixes")
    journal = Journal(repository, ref.name(), engine.state, first={"workflow": name, "source": "engine"})
    entered = journal.append({"remainder": asdict(r), "marker": marker(r), "source": "engine"}, only_new=True)
    return ref, entered is not None


def record_of(entries):
    """The remainder the journal's `remainder` entry holds; ValueError when there is none."""
    for entry in entries:
        if "remainder" in entry:
            return Remainder(**entry["remainder"])
    raise ValueError("the journal holds no remainder")


def of_journals(engine, workflow, since):
    """The journals of this repository that belong to `workflow`. The version is empty: a remainder is not changed from outside."""
    found = []
    for repository, name in Journal.all(engine.state):
        if repository != engine.repository:
            continue
        try:
            ref = refs.of_name(engine.loaded, repository, name)
        except ValueError:
            continue
        if ref.workflow == workflow:
            found.append((ref, ""))
    return found


def pending(engine, epic_tasks):
    """The remainders of this repository not ended yet whose task is one of `epic_tasks`."""
    try:
        workflow = workflow_of(engine.loaded, engine.repository)
    except ValueError:
        return []
    found = []
    for ref, _ in of_journals(engine, workflow, ""):
        entries = Journal(engine.repository, ref.name(), engine.state).read()
        if any("ended" in entry for entry in entries):
            continue
        try:
            record = record_of(entries)
        except (ValueError, TypeError):
            continue
        if record.task in epic_tasks:
            found.append(record)
    return found
