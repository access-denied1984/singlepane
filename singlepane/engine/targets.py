"""The branch a repository delivers into, as settings (C1): a name, or a glob and the rules that pick one branch of it.

`base` is a branch name or a glob; `base_order` lists alternatives, each a list of keys of `SORT_KEYS`; the first alternative
whose every key applies to every candidate sorts them (then by name), and the highest wins. `base_date_pattern` gives the
`year`/`month`/`day` groups the key `name date` reads. Nothing here names a branch or a remote.
"""
import re
from datetime import date
from fnmatch import fnmatchcase


class NoTarget(Exception):
    """No branch matches the repository's `base` (or `base` is unset and no code host is asked)."""


def name_date(name, stamp, glob, pattern, today):
    """The date in the name by `pattern`; a missing year is the one that puts the date nearest `today`; None when the name has none."""
    found = re.fullmatch(pattern, name) if pattern else None
    if not found:
        return None
    groups = found.groupdict()
    try:
        month, day = int(groups["month"]), int(groups["day"])
        if groups.get("year"):
            return date(int(groups["year"]), month, day)
        dates = [date(year, month, day) for year in (today.year - 1, today.year, today.year + 1)]
    except (KeyError, TypeError, ValueError):
        return None
    return min(dates, key=lambda d: abs((d - today).days))


def name_version(name, stamp, glob, pattern, today):
    """The runs of digits and non-digits of the name after the glob's literal prefix: numbers as numbers, text after numbers."""
    prefix = re.split(r"[*?\[]", glob, maxsplit=1)[0]
    rest = name[len(prefix):] if name.startswith(prefix) else name
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold()) for part in re.findall(r"\d+|\D+", rest))


def commit_date(name, stamp, glob, pattern, today):
    return (stamp,)


SORT_KEYS = {"name date": name_date, "name version": name_version, "commit date": commit_date}


def resolve(base, order, pattern, branches, today):
    """The branch `base` stands for among `branches` (`[(name, commit unix time)]`); NoTarget when none matches."""
    if "*" not in base and "?" not in base and "[" not in base:
        return base
    candidates = [(name, stamp) for name, stamp in branches if fnmatchcase(name, base)]
    if not candidates:
        raise NoTarget(f"no branch matches {base!r}")
    for alternative in order:
        keys = [[SORT_KEYS[key](name, stamp, base, pattern, today) for key in alternative] for name, stamp in candidates]
        if all(value is not None for row in keys for value in row):
            ranked = [(*row, name) for row, (name, _) in zip(keys, candidates)]
            return max(ranked)[-1]
    return max(name for name, _ in candidates)


def ref_of(remote, target, base_from):
    """The ref a target is read from: `<remote>/<target>` for `remote`, the local branch for `local`."""
    return f"{remote}/{target}" if base_from == "remote" else target


def of_settings(loaded, repository, workflow, git, host, today=None):
    """The target of a task of `workflow` now: the repository's `base`, a glob resolved over the branches `git` lists, else (a
    remote workflow only) the code host's default branch. NoTarget when it cannot be known."""
    base = loaded.value(f"repositories.{repository}.base")
    base_from = loaded.workflow_value(repository, workflow, "base_from", "remote")
    if not base:
        if base_from == "remote":
            return host.default_branch()
        raise NoTarget("base is not set")
    if "*" not in base and "?" not in base and "[" not in base:
        return base
    rows = git.branches(base, base_from, loaded.workflow_value(repository, workflow, "fetch", True))
    return resolve(base, loaded.repository_value(repository, "base_order"), loaded.repository_value(repository, "base_date_pattern"),
                   rows, today or date.today())
