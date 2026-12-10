"""References: what a journal, an inbox entry, an API object and an event are about (C1).

A reference is `<repository>#<prefix><id>`: the part after the last `#` is the prefix of one of the repository's workflows
(`workflows.<name>.prefix`, `""` or lowercase words ending in `-`) and an id its `id_pattern` accepts. The journal of a reference is
the file `<prefix><id>.jsonl`. Journal `0` holds the repository's notices and is no reference.
"""
import re
from dataclasses import dataclass, field

from .journal import NOTICES
from .settings import SettingsError

PREFIX = re.compile(r"[a-z][a-z-]*-")


@dataclass(frozen=True)
class Ref:
    repository: str           # owner/name; may hold slashes
    workflow: str             # a key of [workflows] in the settings
    id: str                   # task number, PR number, or "<where>-<comment id>" for a mention
    prefix: str = field(default="", compare=False)    # the workflow's prefix when the reference was parsed: part of its name, not of its identity

    def name(self):
        return f"{self.prefix}{self.id}"

    def text(self):
        return f"{self.repository}#{self.name()}"


def workflow_names(loaded, repository):
    """The workflows of the settings and those a repository adds, in first-seen order."""
    def find():
        found = list(loaded.names("workflows"))
        prefix = f"repositories.{repository}.workflows."
        for path in loaded.values:
            if path.startswith(prefix) and (name := path[len(prefix):].partition(".")[0]) not in found:
                found.append(name)
        return found
    return list(loaded.derived(("workflow_names", repository), find))


def enabled(loaded, repository):
    """The workflows the repository runs (its `workflows`) that the settings define, in the order listed; every defined one when none is listed."""
    defined = workflow_names(loaded, repository)
    listed = loaded.repository_value(repository, "workflows")
    return [name for name in (defined if listed is None else listed) if name in defined]


UNSAFE_IDS = ("/", "a/b", "A/B", "1/2", "a/1", "1/a", "_/_", "-/-", "a/", "/a", ".", "..", ".a", ".A", ".1", "._", ".-", "..a", "../a")      # what an id may not be: it names a journal file


def _check(loaded, repository, workflow):
    """The prefix of `workflow` after its checks (None: it has none): empty or lowercase words ending in `-`, an id pattern that fits it."""
    prefix = loaded.workflow_value(repository, workflow, "prefix")
    if prefix is None:
        return None
    path = f"workflows.{workflow}.prefix"
    where = (f"repositories.{repository}.{path}" if f"repositories.{repository}.{path}" in loaded.values else path)
    if prefix and not PREFIX.fullmatch(prefix):
        loaded.fail(where, f"is {prefix!r}: a prefix is empty or lowercase words ending in '-', like \"pr-\"")
    pattern = loaded.workflow_value(repository, workflow, "id_pattern")
    if pattern is None:
        loaded.fail(where, f"has no id_pattern: {workflow} cannot name its references")
    try:
        compiled = re.compile(pattern)
    except re.error as error:
        loaded.fail(where, f"has an id_pattern that is no regular expression ({error}): {pattern!r}")
    if any(compiled.fullmatch(sample) for sample in UNSAFE_IDS):
        loaded.fail(where, f"has an id_pattern that can match a '/', start with '.' or be '..': journal names are built from the id, not {pattern!r}")
    if not prefix and not (compiled.fullmatch("1") and compiled.fullmatch("19") and not any(
            compiled.fullmatch(sample) for sample in ("0", "01", "a", "x-1"))):
        loaded.fail(where, f"is empty, which needs an id_pattern of digits not starting with 0, not {pattern!r}")
    return prefix


def prefixes(loaded, repository):
    """`{workflow: prefix}` of the repository's enabled workflows, checked: none repeats and none is a prefix of another non-empty one
    (a workflow that is not enabled may share a prefix with an enabled one: `task` and `task local`)."""
    return dict(loaded.derived(("prefixes", repository), lambda: _prefixes(loaded, repository)))


def _prefixes(loaded, repository):
    found = {}
    for workflow in workflow_names(loaded, repository):       # every workflow's own prefix is checked, enabled or not
        _check(loaded, repository, workflow)
    for workflow in enabled(loaded, repository):
        prefix = loaded.workflow_value(repository, workflow, "prefix")
        if prefix is None:
            continue
        path = f"workflows.{workflow}.prefix"
        where = (f"repositories.{repository}.{path}" if f"repositories.{repository}.{path}" in loaded.values else path)
        for other, taken in found.items():
            if taken == prefix or (prefix and taken and (prefix.startswith(taken) or taken.startswith(prefix))):
                loaded.fail(where, f"of {workflow} ({prefix!r}) clashes with the prefix {taken!r} of {other}")
        found[workflow] = prefix
    return found


def recognized(loaded, repository):
    """`{workflow: prefix}` of every workflow the settings define, the enabled ones first (a journal is read through the enabled
    workflow with its prefix, else through one that is not enabled)."""
    on = enabled(loaded, repository)
    names = [*on, *(name for name in workflow_names(loaded, repository) if name not in on)]
    return {name: prefix for name in names if (prefix := loaded.workflow_value(repository, name, "prefix")) is not None}


def of_name(loaded, repository, name):
    """The reference whose journal is `name`; ValueError naming `name` when it is none (journal `0` included)."""
    return _of(loaded, repository, name, name)


def _of(loaded, repository, name, text):
    if name == NOTICES:
        raise ValueError(f"{text!r} is no reference: journal {NOTICES} holds the notices of the repository")
    try:
        prefixes(loaded, repository)
    except SettingsError as error:
        raise ValueError(f"{text!r}: {error}") from error
    for workflow, prefix in sorted(recognized(loaded, repository).items(), key=lambda item: -len(item[1])):      # a stable sort: the enabled first
        if name.startswith(prefix) and re.fullmatch(loaded.workflow_value(repository, workflow, "id_pattern"), name[len(prefix):]):
            return Ref(repository, workflow, name[len(prefix):], prefix)
    raise ValueError(f"{text!r} is not a reference: no workflow of {repository} has a prefix and an id that fit {name!r}")


def recorded(entries):
    """The workflow a journal says it was begun by (`{workflow}`, its first entry), None for a journal that does not say."""
    return next((e["workflow"] for e in entries[:1] if "workflow" in e and "step" not in e), None)


def idle(loaded, repository, ref, entries):
    """Why the journal of `ref` is not stepped, else None: its workflow is not enabled, or the one that began it works on something else than
    the enabled workflow of its prefix (`task` -> `task local` continues a journal, both work on a task)."""
    if ref.workflow not in enabled(loaded, repository):
        return f"workflow {ref.workflow} is not enabled"
    began = recorded(entries)
    if began and began != ref.workflow and loaded.workflow_value(repository, began, "works_on") != loaded.workflow_value(repository, ref.workflow, "works_on"):
        return f"workflow {began} began it and works on another thing than {ref.workflow}"
    return None


def parse(loaded, text):
    """`<repository>#<prefix><id>` -> `Ref`; ValueError naming `text`: no `#`, an unknown prefix or an id its pattern refuses."""
    repository, hash_, name = text.rpartition("#")
    if not (repository and hash_ and name):
        raise ValueError(f"{text!r} is not <repository>#<reference>")
    return _of(loaded, repository, name, text)
