"""Finishing a conflicted merge whose every conflicting path is a generated file (the project's
`regenerate_on_conflict`: a list of `{paths: [glob], command: str}`): take one side of those paths, run the
command of their entry in the worktree, check that no conflict marker is left, commit the merge. Any other
conflicting path, a failing command or a leftover marker leaves the merge as it was, conflict markers included,
for the caller to abort or to hand to a worker; the caller runs the project check and pushes.
"""
import fnmatch
import re
import subprocess
from pathlib import Path

COMMAND_TIMEOUT = 1800
MARKER = re.compile(r"^(<<<<<<< |=======$|>>>>>>> )", re.MULTILINE)


def matches(path, patterns):
    """Whether `path` matches a glob of `patterns`; a leading `**/` also matches the repository root."""
    for pattern in patterns:
        if fnmatch.fnmatchcase(path, pattern) or (pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:])):
            return True
    return False


def _git(tree, *args, identity=()):
    return subprocess.run(["git", *identity, "-C", str(tree), *args], capture_output=True, text=True)


def conflicting(tree):
    return _git(tree, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()


def resolve(tree, rules, identity=()):
    """`(True, files)` when the merge in progress in `tree` was finished by the commands of `rules`, else
    `(False, files)` with the merge still in progress; `files` are the conflicting paths. `identity` is the
    `-c user.name=... -c user.email=...` arguments of the merge commit."""
    files = conflicting(tree)
    if not files or not rules:
        return False, files
    entries = {}                                   # command -> the conflicting paths of its entry
    for path in files:
        entry = next((r for r in rules if matches(path, r["paths"])), None)
        if entry is None:
            return False, files
        entries.setdefault(entry["command"], []).append(path)
    for path in files:
        if _git(tree, "checkout", "--ours", "--", path).returncode:
            return _restore(tree, files)
    for command, paths in entries.items():
        try:
            done = subprocess.run(["bash", "-c", command], cwd=str(tree), capture_output=True, text=True,
                                  timeout=COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            return _restore(tree, files)
        if done.returncode:
            return _restore(tree, files)
    for path in files:
        target = Path(tree) / path
        if not target.is_file() or MARKER.search(target.read_text(errors="replace")):
            return _restore(tree, files)
    if _git(tree, "add", "--", *files).returncode or conflicting(tree):
        return _restore(tree, files)
    if _git(tree, "commit", "-q", "--no-edit", identity=identity).returncode:
        return _restore(tree, files)
    return True, files


def _restore(tree, files):
    """The conflict as the merge left it (markers in the files, the paths unmerged), for the next hand."""
    _git(tree, "reset", "-q", "--", *files)
    _git(tree, "checkout", "-m", "--", *files)
    return False, files
