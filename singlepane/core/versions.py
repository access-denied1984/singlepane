"""Installed versions of singlepane: the command runs from one of them, never from the clone it delivers into.

    <root>/versions/<commit>/{src, venv, bin/<command>}   one version: the tree of a commit, its venv and its wrapper
    <root>/current                                        a symlink to the version that runs, switched by atomic rename
    <root>/next                                           the commit installed but not yet switched to
    <root>/layout.json                                    the clone the versions come from, the command name, its bin dir
    <bin dir>/<command>                                   a symlink to <root>/current/bin/<command>

A merge into the clone installs the next version beside the running one (`install`); `switch` points `current` at it,
and `update.apply` (settings/workflow.py) says when: `between_runs` switches only while singlepane is idle (`idle`),
`manual` never (the owner runs `singlepane update --switch`). A version is never changed after it was installed, so a
process that started from an older one keeps its code.
"""
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

from . import events

KEEP = 3        # versions kept: the one that runs, the one waiting and the last ones before them


def default_root():
    return Path.home() / ".local" / "share" / "singlepane"


def sweep_lock_path():
    """The lock file one tick at a time holds: `HARNESS_SWEEP_LOCK`, else ~/.local/state/harness/sweep.lock."""
    named = os.environ.get("HARNESS_SWEEP_LOCK")
    return Path(named) if named else Path.home() / ".local" / "state" / "harness" / "sweep.lock"


def layout_file(root):
    return Path(root) / "layout.json"


def layout(root):
    """`{source, command, bin_dir}` recorded by the first install, or None when singlepane was not installed so."""
    found = events.load_json(layout_file(root), None)
    return found if isinstance(found, dict) and {"source", "command", "bin_dir"} <= set(found) else None


def _git(clone, *args, text=True):
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=text, check=True).stdout


def version_dir(root, commit):
    return Path(root) / "versions" / commit


def current(root):
    """The commit the command runs from, or None."""
    link = Path(root) / "current"
    return link.resolve().name if link.is_symlink() and link.exists() else None


def pending(root):
    """The installed commit waiting for a switch, or None."""
    file = Path(root) / "next"
    wanted = file.read_text().strip() if file.is_file() else ""
    return wanted if wanted and wanted != current(root) and version_dir(root, wanted).is_dir() else None


def resolves_to(root, command, bin_dir):
    """The version directory the command resolves to now, or None."""
    link = Path(bin_dir) / command
    return link.resolve().parent.parent if link.is_symlink() and link.exists() else None


def install(clone, root, bin_dir, command, python=None):
    """Installs the tree of `clone`'s HEAD as a version beside the others and records it as `next`; the command keeps
    running from what it ran from. Returns the commit. A version that already exists is left as it is."""
    root, python = Path(root), python or sys.executable
    commit = _git(clone, "rev-parse", "HEAD").strip()
    target = version_dir(root, commit)
    if not target.is_dir():
        building = target.with_name(f".{commit}.{os.getpid()}.tmp")
        shutil.rmtree(building, ignore_errors=True)
        try:
            (building / "src").mkdir(parents=True)
            archive = _git(clone, "archive", "--format=tar", commit, text=False)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
                tree.extractall(building / "src", filter="tar")
            subprocess.run([python, "-m", "venv", "--without-pip", str(building / "venv")], check=True, capture_output=True)
            from . import pathinstall           # the wrapper text is the one `install` without pip has always written
            wrapper = building / "bin" / command
            wrapper.parent.mkdir()
            wrapper.write_text(pathinstall.wrapper_text(target / "src", target / "venv" / "bin" / "python", command))
            wrapper.chmod(0o755)
            building.rename(target)
        finally:
            shutil.rmtree(building, ignore_errors=True)
    events.write_atomic(layout_file(root), json.dumps({"source": str(Path(clone).resolve()), "command": command,
                                                       "bin_dir": str(bin_dir)}))
    events.write_atomic(root / "next", commit)
    return commit


def _replace_link(link, target):
    """Points the symlink `link` at `target` by renaming a new link over it: it never does not exist."""
    link = Path(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    fresh = link.with_name(f".{link.name}.{os.getpid()}.new")
    if fresh.is_symlink() or fresh.exists():
        fresh.unlink()
    os.symlink(target, fresh)
    os.replace(fresh, link)


def switch(root, commit, bin_dir, command):
    """Makes `commit` the version the command runs from (one atomic rename of `current`); the command is a symlink
    through `current`, put in place when it is not one yet."""
    root = Path(root)
    if not version_dir(root, commit).is_dir():
        raise FileNotFoundError(f"version {commit} is not installed in {root}")
    _replace_link(root / "current", version_dir(root, commit))
    command_link = Path(bin_dir) / command
    wanted = str(root / "current" / "bin" / command)
    if not command_link.is_symlink() or os.readlink(command_link) != wanted:
        _replace_link(command_link, wanted)
    if (root / "next").is_file() and (root / "next").read_text().strip() == commit:
        (root / "next").unlink()
    prune(root)


def prune(root, keep=KEEP):
    """Removes the oldest versions beyond `keep`; the running one and the waiting one stay."""
    versions = Path(root) / "versions"
    if not versions.is_dir():
        return
    held = {current(root), (Path(root) / "next").read_text().strip() if (Path(root) / "next").is_file() else None}
    found = sorted((d for d in versions.iterdir() if d.is_dir() and not d.name.startswith(".")),
                   key=lambda d: d.stat().st_mtime, reverse=True)
    for old in found[keep:]:
        if old.name not in held:
            shutil.rmtree(old, ignore_errors=True)


def _busy_file(path, own=None):
    """True when another open file description holds a lock on `path`; `own` (an fd) is the caller's own lock."""
    if own is not None:
        try:
            mine, there = os.fstat(own), os.stat(path)
            if (mine.st_dev, mine.st_ino) == (there.st_dev, there.st_ino):
                return False
        except OSError:
            pass
    try:
        with open(path, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        return False
    return False


def idle(state_dirs, sweep_lock=None, own_lock_fd=None, running=lambda: None):
    """`(True, "")` when singlepane is idle, else `(False, why)`: no `events.hold` lock of any subject in the state
    dirs is held, no tick or `events run` pass holds the sweep lock (the caller's own, `own_lock_fd`, left out), and
    `running()` names no board task of a live run that is `running` (it returns that task's id, else None)."""
    for state_dir in state_dirs:
        for lock in sorted((Path(state_dir) / "locks").glob("*.lock")):
            if _busy_file(lock):
                return False, f"a lock is held: {lock}"
    sweep = Path(sweep_lock) if sweep_lock else sweep_lock_path()
    if sweep.exists() and _busy_file(sweep, own_lock_fd):
        return False, f"a tick holds {sweep}"
    task = running()
    if task:
        return False, f"board task {task} of a live run is running"
    return True, ""


def running_task(projects, state_dir_of):
    """The id of a board task of a live run that is `running`, or None. A board that cannot be read counts as busy."""
    from . import kanban_run
    try:
        last = []
        for project in projects:
            for path in kanban_run.run_files(state_dir_of(project.repo)):
                run = json.loads(Path(path).read_text())
                if run["phase"] in kanban_run.ACTIVE and run.get("tasks"):
                    last.append(run["tasks"][-1])
        for shown in (kanban_run.board_tasks(last) if last else []):
            if shown["task"].get("status") == "running":
                return shown["task"]["id"]
    except (kanban_run.KanbanError, OSError, ValueError, subprocess.SubprocessError, KeyError) as error:
        return f"(the board is not readable: {error})"
    return None


def source_of(root=None):
    """The clone the installed versions come from, or None."""
    found = layout(root or default_root())
    return Path(found["source"]) if found else None


def apply_pending(projects, state_dir_of, apply, root=None, own_lock_fd=None, sweep_lock=None, running=None):
    """Switches to the installed version that waits when `apply` is `between_runs` and singlepane is idle; returns the
    commit switched to, else None. Called by the tick and after an own merge."""
    root = Path(root or default_root())
    found, wanted = layout(root), pending(root)
    if found is None or wanted is None or apply != "between_runs":
        return None
    ok, _ = idle([state_dir_of(p.repo) for p in projects], sweep_lock, own_lock_fd,
                 running or (lambda: running_task(projects, state_dir_of)))
    if not ok:
        return None
    switch(root, wanted, found["bin_dir"], found["command"])
    return wanted


def after_merge(repo, projects, state_dir_of, apply, root=None, python=None, **idle_args):
    """After a merge into `repo`: when it is the clone singlepane is installed from, the next version is installed
    beside the running one, and switched to at once when `apply` allows and singlepane is idle. Returns the commit
    installed, or None when `repo` is not that clone."""
    root = Path(root or default_root())
    found = layout(root)
    if found is None or Path(found["source"]).resolve() != Path(repo).resolve():
        return None
    commit = install(repo, root, found["bin_dir"], found["command"], python)
    apply_pending(projects, state_dir_of, apply, root, **idle_args)
    return commit

