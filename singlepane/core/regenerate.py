"""Finishing a conflicted merge whose every conflicting path is a generated file (the project's
`regenerate_on_conflict`: a list of `{paths: [glob], command: str}`): take one side of those paths, run the
command of their entry in the worktree, check that no conflict marker is left, commit the merge. Any other
conflicting path, a failing command or a leftover marker leaves the merge as it was, conflict markers included,
for the caller to abort or to hand to a worker; the caller runs the project check and pushes.
"""
import fnmatch
import os
import re
import shutil
import subprocess
import tempfile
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
    saved = _snapshot(tree)
    for path in files:
        if _git(tree, "checkout", "--ours", "--", path).returncode:
            return _restore(tree, files, saved)
    for command, paths in entries.items():
        try:
            done = subprocess.run(["bash", "-c", command], cwd=str(tree), capture_output=True, text=True,
                                  timeout=COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            return _restore(tree, files, saved)
        if done.returncode:
            return _restore(tree, files, saved)
    for path in files:
        target = Path(tree) / path
        if not target.is_file() or MARKER.search(target.read_text(errors="replace")):
            return _restore(tree, files, saved)
    if _git(tree, "add", "--", *files).returncode or conflicting(tree):
        return _restore(tree, files, saved)
    if _git(tree, "commit", "-q", "--no-edit", identity=identity).returncode:
        return _restore(tree, files, saved)
    return True, files


def _index_env(tree, index):
    return {**os.environ, "GIT_INDEX_FILE": index}


def _snapshot(tree):
    """The merge as it stands: its unmerged index entries (all stages), the worktree as a tree object and the
    untracked paths, so that `_restore` can put back what a failed command or step changed."""
    stages = _git(tree, "ls-files", "-u").stdout
    untracked = set(_git(tree, "ls-files", "-o", "--exclude-standard", "-z").stdout.split("\0"))
    index = _git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip()
    scratch = tempfile.mkdtemp()
    try:
        copy = os.path.join(scratch, "index")
        shutil.copy(index, copy)
        env = _index_env(tree, copy)
        subprocess.run(["git", "-C", str(tree), "add", "-A"], env=env, capture_output=True)
        written = subprocess.run(["git", "-C", str(tree), "write-tree"], env=env, capture_output=True, text=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {"stages": stages, "untracked": untracked, "tree": written.stdout.strip()}


def _restore(tree, files, saved):
    """The conflict as the merge left it: the three index stages of the paths, the files with their markers, and
    everything a command changed or created undone, for the next hand."""
    scratch = tempfile.mkdtemp()
    try:
        copy = os.path.join(scratch, "index")
        env = _index_env(tree, copy)
        if saved["tree"]:
            subprocess.run(["git", "-C", str(tree), "read-tree", saved["tree"]], env=env, capture_output=True)
            subprocess.run(["git", "-C", str(tree), "checkout-index", "-a", "-f"], env=env, capture_output=True)
        now = set(_git(tree, "ls-files", "-o", "--exclude-standard", "-z").stdout.split("\0"))
        for path in now - saved["untracked"] - {""}:
            target = Path(tree) / path
            if target.is_file() or target.is_symlink():
                target.unlink()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    _git(tree, "update-index", "--force-remove", "--", *files)
    if saved["stages"]:
        subprocess.run(["git", "-C", str(tree), "update-index", "--index-info"], input=saved["stages"],
                       capture_output=True, text=True)
    return False, files
