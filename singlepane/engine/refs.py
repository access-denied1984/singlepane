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
    found = list(loaded.names("workflows"))
    prefix = f"repositories.{repository}.workflows."
    for path in loaded.values:
        if path.startswith(prefix) and (name := path[len(prefix):].partition(".")[0]) not in found:
            found.append(name)
    return found


def prefixes(loaded, repository):
    """`{workflow: prefix}` of the repository, checked: a prefix is `""` or lowercase words ending in `-`; none repeats, none is
    a prefix of another non-empty one, and the empty prefix goes with an id of digits not starting with 0."""
    found = {}
    for workflow in workflow_names(loaded, repository):
        prefix = loaded.workflow_value(repository, workflow, "prefix")
        if prefix is None:
            continue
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
        if not prefix and not (compiled.fullmatch("1") and compiled.fullmatch("19") and not any(
                compiled.fullmatch(sample) for sample in ("0", "01", "a", "x-1"))):
            loaded.fail(where, f"is empty, which needs an id_pattern of digits not starting with 0, not {pattern!r}")
        for other, taken in found.items():
            if taken == prefix or (prefix and taken and (prefix.startswith(taken) or taken.startswith(prefix))):
                loaded.fail(where, f"of {workflow} ({prefix!r}) clashes with the prefix {taken!r} of {other}")
        found[workflow] = prefix
    return found


def of_name(loaded, repository, name):
    """The reference whose journal is `name`; ValueError naming `name` when it is none (journal `0` included)."""
    return _of(loaded, repository, name, name)


def _of(loaded, repository, name, text):
    if name == NOTICES:
        raise ValueError(f"{text!r} is no reference: journal {NOTICES} holds the notices of the repository")
    try:
        found = prefixes(loaded, repository)
    except SettingsError as error:
        raise ValueError(f"{text!r}: {error}") from error
    for workflow, prefix in sorted(found.items(), key=lambda item: -len(item[1])):
        if name.startswith(prefix) and re.fullmatch(loaded.workflow_value(repository, workflow, "id_pattern"), name[len(prefix):]):
            return Ref(repository, workflow, name[len(prefix):], prefix)
    raise ValueError(f"{text!r} is not a reference: no workflow of {repository} has a prefix and an id that fit {name!r}")


def parse(loaded, text):
    """`<repository>#<prefix><id>` -> `Ref`; ValueError naming `text`: no `#`, an unknown prefix or an id its pattern refuses."""
    repository, hash_, name = text.rpartition("#")
    if not (repository and hash_ and name):
        raise ValueError(f"{text!r} is not <repository>#<reference>")
    return _of(loaded, repository, name, text)
