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
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

from . import legacy

KEEP = 3        # versions kept: the one that runs, the one waiting and the last ones before them


def write_atomic(path, text):
    """Writes `text` (str or bytes) to `path` through a temp file, fsync and rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with tmp.open("wb" if isinstance(text, bytes) else "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return default


def default_root():
    return legacy.folder(Path.home() / ".local" / "share" / "vataga")














def layout_file(root):
    return Path(root) / "layout.json"


def layout(root):
    """`{source, command, bin_dir}` recorded by the first install, or None when vataga was not installed so."""
    found = load_json(layout_file(root), None)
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
    write_atomic(layout_file(root), json.dumps({"source": str(Path(clone).resolve()), "command": command,
                                                       "bin_dir": str(bin_dir), "sites": sites}))
    write_atomic(root / "next", commit)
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










def source_of(root=None):
    """The clone the installed versions come from, or None."""
    found = layout(root or default_root())
    return Path(found["source"]) if found else None






