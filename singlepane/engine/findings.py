"""Findings (C13): something a role saw in the code that looks wrong, entered once and worked on by the workflow of the settings.

A finding is a record (`file:line`, what was seen, why it looks wrong, a status that starts as `unverified`), its text form and a marker:
the first 12 hex digits of the sha256 of the location, what was seen and why, spacing ignored. The marker is the id of the finding's journal
`<prefix><marker>` (`finding-<marker>`), so the same finding is never entered twice: the journal is made once, under its lock, and holds the
record in its second entry (the first names the workflow). The workflow is the enabled one that `works_on` findings and `starts_from` the
`command` (`engine finding add`); the daemon finds its journals through the source `command` and steps them like any other reference.
"""
import hashlib
import re
from dataclasses import asdict, dataclass

from . import refs
from .journal import Journal

UNVERIFIED = "unverified"
WORKS_ON = "finding"
SOURCE = "command"
LOCATION = re.compile(r"[^:\s][^:]*:[1-9][0-9]*(-[1-9][0-9]*)?")      # file:line, or file:first-last
_LABELS = (("Location", "location"), ("Seen", "seen"), ("Why it looks wrong", "why"), ("Status", "status"))


@dataclass(frozen=True)
class Finding:
    location: str       # file:line
    seen: str           # what was seen
    why: str            # why it looks wrong
    status: str = UNVERIFIED


def _line(text):
    """One line of text: every run of white space is one space."""
    return " ".join(str(text).split())


def make(location, seen, why, status=UNVERIFIED):
    """The finding of these fields, each as one line; ValueError naming the field that is empty or not `file:line`."""
    found = Finding(_line(location), _line(seen), _line(why), _line(status))
    if not LOCATION.fullmatch(found.location):
        raise ValueError(f"location must be file:line, not {location!r}")
    for name in ("seen", "why", "status"):
        if not getattr(found, name):
            raise ValueError(f"{name} of a finding must be said")
    return found


def marker(finding):
    """What names a finding: the same location, seen and why (spacing aside) are the same finding. The status is no part of it."""
    return hashlib.sha256("\n".join((finding.location, finding.seen, finding.why)).encode()).hexdigest()[:12]


def text(finding):
    return "\n".join([f"Finding {marker(finding)}", *(f"{label}: {getattr(finding, key)}" for label, key in _LABELS)])


def parse(body):
    """The finding `text` wrote; ValueError when `body` is not one or its marker is not its own."""
    lines = str(body).split("\n")
    head = re.fullmatch(r"Finding ([0-9a-f]{12})", lines[0]) if lines else None
    if head is None or len(lines) != len(_LABELS) + 1:
        raise ValueError("not the text of a finding")
    fields = {}
    for line, (label, key) in zip(lines[1:], _LABELS):
        if not line.startswith(f"{label}: "):
            raise ValueError(f"not the text of a finding: {label!r} expected")
        fields[key] = line[len(label) + 2:]
    found = make(**fields)
    if marker(found) != head.group(1):
        raise ValueError("not the text of a finding: its marker is not its own")
    return found


def record_of(entries):
    """The finding the journal's `finding` entry holds; ValueError when there is none."""
    for entry in entries:
        if "finding" in entry:
            return make(**entry["finding"])
    raise ValueError("the journal holds no finding")


def workflow_of(loaded, repository):
    """The enabled workflow that works on findings and takes them from the command (the settings allow one source to one workflow);
    ValueError when there is none."""
    for name in refs.enabled(loaded, repository):
        if loaded.workflow_value(repository, name, "works_on") == WORKS_ON and loaded.workflow_value(repository, name, "starts_from") == SOURCE:
            return name
    raise ValueError(f"{repository} runs no workflow with works_on = \"finding\" and starts_from = \"command\": a finding has nowhere to go")


def enter(engine, finding):
    """`(Ref, entered)`: the finding's journal, made now (`entered`) or there already. The record is written once, under the journal's lock."""
    loaded, repository = engine.loaded, engine.repository
    name = workflow_of(loaded, repository)
    prefix = loaded.workflow_value(repository, name, "prefix") or ""
    ref = refs.of_name(loaded, repository, f"{prefix}{marker(finding)}")
    if ref.workflow != name:
        raise ValueError(f"the reference {ref.text()} belongs to {ref.workflow}, not to {name}: give the workflows distinct prefixes")
    journal = Journal(repository, ref.name(), engine.state, first={"workflow": name, "source": "engine"})
    entered = journal.append({"finding": asdict(finding), "marker": marker(finding), "source": SOURCE}, only_new=True)
    return ref, entered is not None


def of_command(engine, workflow, since):
    """The journals of this repository that belong to `workflow`: the findings the command entered. The version is empty: a finding is not changed from outside."""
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


def enter_all(engine, items):
    """`(new, problems)` of the findings a role's result carries: each item that is a mapping with a `location` is entered as the command enters it
    (once: a retry finds its journal there); other items (a reviewer's plain lines, a QA finding with a title and a body) are not findings of this kind.
    `new` are the refs made now; `problems` say what was refused (a field missing, no workflow for findings)."""
    new, problems = [], []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or "location" not in item:
            continue
        try:
            ref, entered = enter(engine, make(item["location"], item.get("seen", ""), item.get("why", "")))
        except ValueError as error:
            problems.append(str(error))
            continue
        if entered:
            new.append(ref)
    return new, problems
