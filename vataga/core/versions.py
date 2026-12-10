"""Installed versions of vataga: the command runs from one of them, never from the clone it delivers into.

    <root>/versions/<commit>/{src, venv, bin/<command>}   one version: the tree of a commit, its venv and its wrapper
    <root>/current                                        a symlink to the version that runs, switched by atomic rename
    <root>/next                                           the commit installed but not yet switched to
    <root>/layout.json                                    the clone the versions come from, the command name, its bin dir
    <bin dir>/<command>                                   a symlink to <root>/current/bin/<command>

A merge into the clone installs the next version beside the running one (`install`); `switch` points `current` at it,
and `update.apply` (settings/workflow.py) says when: `between_runs` switches only while vataga is idle (`idle`),
`manual` never (the owner runs `vataga update --switch`). A version is never changed after it was installed, so a
process that started from an older one keeps its code.

Every process that works (a tick, a reconcile, `events run`) holds the shared activity lock for its whole life
(`enter_activity`), and a switch holds it exclusively while it checks `idle` and renames `current` (`exclusive`): no
process starts in between, and a process that started from the version just replaced runs again from the current one.
The venv of a version sees the site directories of the python that installed it (`adapter_sites`), so the adapters and
the packages installed there stay discoverable after a switch.
"""
from .. import shipped
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from . import events, legacy

KEEP = 3        # versions kept: the one that runs, the one waiting and the last ones before them


def default_root():
    return legacy.folder(Path.home() / ".local" / "share" / "vataga")


def sweep_lock_path():
    """The lock file one tick at a time holds: `HARNESS_SWEEP_LOCK`, else ~/.local/state/harness/sweep.lock."""
    named = os.environ.get("HARNESS_SWEEP_LOCK")
    return Path(named) if named else Path.home() / ".local" / "state" / "harness" / "sweep.lock"


def activity_lock_path():
    """The lock file next to the sweep lock that every working process holds shared (`enter_activity`)."""
    return sweep_lock_path().with_name("activity.lock")


_shared = []        # the descriptor of the shared activity lock this process holds, if any


def enter_activity(path=None):
    """Takes the shared activity lock and keeps it until the process ends (or `leave_activity`); waits while a switch
    holds it exclusively. Returns the descriptor."""
    leave_activity()
    path = Path(path) if path else activity_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    _shared.append((fd, path))
    return fd


def leave_activity():
    while _shared:
        os.close(_shared.pop()[0])


@contextmanager
def exclusive(path=None):
    """Yields True with the activity lock held exclusively (this process's own shared hold is given up meanwhile and
    taken again after), False when another process works (its shared hold) or switches (its exclusive hold)."""
    held = _shared[-1][1] if _shared else None
    leave_activity()
    path = Path(path) if path else (held or activity_lock_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except BlockingIOError:
            got = False
        yield got
    finally:
        os.close(fd)
        if held is not None:
            enter_activity(held)


def layout_file(root):
    return Path(root) / "layout.json"


def layout(root):
    """`{source, command, bin_dir}` recorded by the first install, or None when vataga was not installed so."""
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


def own_version(root=None):
    """The commit of the installed version this code runs from, or None when it runs from somewhere else (a clone)."""
    versions_dir = (Path(root) if root else default_root()) / "versions"
    try:
        return Path(__file__).resolve().relative_to(versions_dir.resolve()).parts[0]
    except (ValueError, IndexError):
        return None


def stale(root=None):
    """True when this process runs from an installed version that is no longer the one the command runs."""
    own, wanted = own_version(root), current(Path(root) if root else default_root())
    return own is not None and wanted is not None and own != wanted


def command_argv(root=None):
    """The command that starts vataga now: the installed command (it follows `current`), else this python's
    `-m vataga`. A process started from it runs the version that is current when it starts."""
    found = layout(Path(root) if root else default_root())
    if found:
        link = Path(found["bin_dir"]) / found["command"]
        if link.is_symlink() and link.exists():
            return [str(link)]
    return [sys.executable, "-m", "vataga"]


def child_env(env, root=None):
    """`env` without the `PYTHONPATH` entries that name an installed version: a child started from the command sets
    its own, and the entry of the version this process runs from must not follow it."""
    versions_dir = str((Path(root) if root else default_root()) / "versions")
    kept = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part and not part.startswith(versions_dir)]
    out = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    if kept:
        out["PYTHONPATH"] = os.pathsep.join(kept)
    return out


SITES_CODE = ("import json, site; found = list(site.getsitepackages()); "
              "found += [site.getusersitepackages()] if site.ENABLE_USER_SITE else []; print(json.dumps(found))")


def adapter_sites(python, root):
    """The site directories whose packages the venv of a version must still see: those of `python`, which is where
    the adapters and their dependencies were installed. A `python` that is itself an installed version passes on the
    directories its first install recorded."""
    where = Path(os.path.abspath(python))           # a venv's python is a link to the base one: only the directories resolve
    if (where.parent.resolve() / where.name).is_relative_to(Path(root).resolve() / "versions"):
        recorded = (layout(root) or {}).get("sites")
        if isinstance(recorded, list):
            return recorded
    done = subprocess.run([python, "-c", SITES_CODE], capture_output=True, text=True, check=True)
    return [site for site in json.loads(done.stdout) if Path(site).is_dir()]


def configured_python(config=None):
    """The `daemon.python` setting of this machine, or None when the settings cannot be read."""
    from ..engine import settings
    try:
        return settings.load(None, config, shipped=shipped.DIR).value("daemon.python")
    except (settings.SettingsError, OSError):
        return None


def install(clone, root, bin_dir, command, python=None, sites=None, venv_python=None, config=None):
    """Installs the tree of `clone`'s HEAD as a version beside the others and records it as `next`; the command keeps
    running from what it ran from. Returns the commit. A version that already exists is left as it is. `python` is the
    installing interpreter, whose site directories the version keeps seeing; the venv is built from `venv_python`, else
    from the `daemon.python` setting of the machine file `config` (`pathinstall.stable_python`), so it does not hang on
    the environment that ran the install."""
    from . import pathinstall
    root, python = Path(root), python or sys.executable
    venv_python = venv_python or pathinstall.stable_python(configured_python(config) or "python3")
    sites = adapter_sites(python, root) if sites is None else [str(site) for site in sites]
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
            subprocess.run([venv_python, "-m", "venv", "--without-pip", str(building / "venv")], check=True, capture_output=True)
            for packages in (building / "venv").glob("lib/python*/site-packages"):
                (packages / "vataga-adapters.pth").write_text(
                    "".join(f"import site; site.addsitedir({site!r})\n" for site in sites))
            wrapper = building / "bin" / command
            wrapper.parent.mkdir()
            wrapper.write_text(pathinstall.wrapper_text(target / "src", target / "venv" / "bin" / "python", command))
            wrapper.chmod(0o755)
            building.rename(target)
        finally:
            shutil.rmtree(building, ignore_errors=True)
    events.write_atomic(layout_file(root), json.dumps({"source": str(Path(clone).resolve()), "command": command,
                                                       "bin_dir": str(bin_dir), "sites": sites}))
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
    """`(True, "")` when vataga is idle, else `(False, why)`: no `events.hold` lock of any subject in the state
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


def live_task_ids(projects, state_dir_of):
    """The board tasks that can hold a worker: of every run not ended, its last task, the QA task that has no verdict
    (in any phase) and the task of a role waiting after the merge (`route_wait`); of a merged run only what it still
    owes (`after_merge`, a route)."""
    from . import kanban_run
    ids = []
    for project in projects:
        for path in kanban_run.run_files(state_dir_of(project.repo)):
            run = json.loads(Path(path).read_text())
            phase = run.get("phase")
            owed = bool(run.get("after_merge") or run.get("route_wait") or run.get("route_start"))
            if phase in ("DECLINED", "REMOVED") or (phase == "MERGED" and not owed):
                continue
            ids += run.get("tasks", [])[-1:]
            if (run.get("qa") or {}).get("task") and not run["qa"].get("verdict"):
                ids.append(run["qa"]["task"])
            ids += [(run.get("route_wait") or {}).get("task")] if (run.get("route_wait") or {}).get("task") else []
    return list(dict.fromkeys(ids))


def running_task(projects, state_dir_of):
    """The id of a board task of a live run that is `running`, or None. A board that cannot be read, a task it does
    not know and a run file that cannot be read count as busy: the answer names what could not be read."""
    from . import kanban_run
    try:
        ids = live_task_ids(projects, state_dir_of)
        with ThreadPoolExecutor(max_workers=8) as pool:
            shown = list(pool.map(kanban_run.board_task, ids))
        for found in shown:
            if found["task"].get("status") == "running":
                return found["task"]["id"]
    except (kanban_run.KanbanError, OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as error:
        return f"(the board is not readable: {error})"
    return None


def source_of(root=None):
    """The clone the installed versions come from, or None."""
    found = layout(root or default_root())
    return Path(found["source"]) if found else None


def apply_pending(projects, state_dir_of, apply, root=None, own_lock_fd=None, sweep_lock=None, running=None):
    """Switches to the installed version that waits when `apply` is `between_runs` and vataga is idle; returns the
    commit switched to, else None. Called by the tick and after an own merge."""
    root = Path(root or default_root())
    found, wanted = layout(root), pending(root)
    if found is None or wanted is None or apply != "between_runs":
        return None
    with exclusive() as quiet:          # no tick or `events run` starts, or is running, while this checks and switches
        if not quiet:
            return None
        ok, _ = idle([state_dir_of(p.repo) for p in projects], sweep_lock, own_lock_fd,
                     running or (lambda: running_task(projects, state_dir_of)))
        if not ok:
            return None
        switch(root, wanted, found["bin_dir"], found["command"])
    return wanted


def install_after_merge(repo, root=None, python=None, config=None):
    """After a merge into `repo`: when it is the clone vataga is installed from, the next version is installed
    beside the running one. Returns the commit installed, or None when `repo` is not that clone."""
    root = Path(root or default_root())
    found = layout(root)
    if found is None or Path(found["source"]).resolve() != Path(repo).resolve():
        return None
    return install(repo, root, found["bin_dir"], found["command"], python, config=config)


def after_merge(repo, projects, state_dir_of, apply, root=None, python=None, config=None, **idle_args):
    """`install_after_merge`, and the switch to the new version at once when `apply` allows and vataga is idle."""
    commit = install_after_merge(repo, root, python, config)
    if commit:
        apply_pending(projects, state_dir_of, apply, root, **idle_args)
    return commit
