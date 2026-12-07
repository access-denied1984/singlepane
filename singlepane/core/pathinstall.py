"""What `install` writes besides the versions (core/versions.py): the wrapper text of a version and the .pth file.

The wrapper (named as the command that installed: ``singlepane`` or ``harness``) puts the version's tree on
``PYTHONPATH`` and runs ``python -P -m singlepane`` from the version's venv; the ``.pth`` file in an active
site-packages directory names the ``current`` link and makes ``import singlepane`` work from any directory. The
``.pth`` is rewritten only when its text differs; the ``.pth`` of the old name is removed.
"""
import importlib.metadata
import json
import os
import shlex
import subprocess
import site
import sys
import sysconfig
import urllib.parse
import urllib.request
from pathlib import Path

from ..settings.names import ENV_PROG

PTH_NAME = "singlepane.pth"
OLD_PTH_NAME = "agent-harness.pth"
DISTRIBUTION = "singlepane"
OLD_DISTRIBUTION = "agent-harness"
CONSOLE_SCRIPTS = ("singlepane",)


def have_pip(python):
    return subprocess.run([python, "-m", "pip", "--version"], capture_output=True, text=True).returncode == 0


def old_distribution_installed():
    """True when this python has the distribution `agent-harness` (the product's name before `singlepane`)."""
    try:
        importlib.metadata.distribution(OLD_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def installed_from(clone, path=None):
    """True when the distribution `singlepane` is installed here as an editable install of `clone` (pip's
    `direct_url.json` names the directory); `path` limits the search to those directories."""
    for dist in importlib.metadata.distributions(name=DISTRIBUTION, path=path) if path is not None \
            else importlib.metadata.distributions(name=DISTRIBUTION):
        try:
            direct = json.loads(dist.read_text("direct_url.json") or "{}")
        except ValueError:
            continue
        url = urllib.parse.urlparse(direct.get("url", ""))
        if direct.get("dir_info", {}).get("editable") and url.scheme == "file" \
                and Path(urllib.request.url2pathname(url.path)).resolve() == Path(clone).resolve():
            return True
    return False


def user_scripts_dir():
    """The directory where `pip install --user` puts console scripts."""
    return Path(sysconfig.get_path("scripts", sysconfig.get_preferred_scheme("user")))


def console_scripts_present(scripts_dir):
    """True when the console script exists as a file in `scripts_dir` (checked as a file: removing the old distribution
    can delete a script the new one's metadata still lists)."""
    return all((Path(scripts_dir) / name).exists() for name in CONSOLE_SCRIPTS)


def user_bin():
    return Path.home() / ".local" / "bin"


def user_site():
    return Path(site.getusersitepackages())


def in_virtualenv(directory):
    """True when `directory` is the `bin` of a virtual environment (`pyvenv.cfg` beside it, or the active `VIRTUAL_ENV`)."""
    directory = Path(directory)
    active = os.environ.get("VIRTUAL_ENV")
    return (directory.parent / "pyvenv.cfg").is_file() or bool(active and directory.parent == Path(active))


def stable_python(name="python3", path=None):
    """The interpreter the launcher and the unit run: `name` as given when it is a path (the owner chose it), else the
    first executable of that name on `path` (default `PATH`) outside a virtual environment, so removing the environment
    that ran the install does not take it away. With none on `path`, the base interpreter of this one."""
    if os.sep in str(name):
        return str(name)
    for directory in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep):
        found = Path(directory or ".") / name
        if directory and found.is_file() and os.access(found, os.X_OK) and not in_virtualenv(directory):
            return str(found)
    return getattr(sys, "_base_executable", None) or sys.executable


def wrapper_text(clone, python=None, command="singlepane", path=None):
    """`python` None: the stable interpreter (`stable_python`); a given one is used as given."""
    python = python or stable_python(path=path)
    return ("#!/bin/sh\n"
            f"PYTHONPATH={shlex.quote(str(clone))}${{PYTHONPATH:+:$PYTHONPATH}} export PYTHONPATH\n"
            f"{ENV_PROG}={command} export {ENV_PROG}\n"
            f"exec {shlex.quote(str(python))} -P -m singlepane \"$@\"\n")


def _write(path, text, mode):
    """True when the file was created or changed."""
    if path.is_file() and path.read_text() == text and (path.stat().st_mode & 0o777) == mode:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return True


def write_pth(target, site_dir, stale_site_dir=None):
    """Writes the .pth file naming `target` in `site_dir` and removes the .pth files of the old name and of the stale
    site directory; returns the paths that changed."""
    pth = Path(site_dir) / PTH_NAME
    changed = [pth] if _write(pth, f"{target}\n", 0o644) else []
    site_dirs_ = [Path(site_dir)] + ([Path(stale_site_dir)] if stale_site_dir is not None else [])
    for directory in site_dirs_:
        for name in (OLD_PTH_NAME, PTH_NAME):
            stale = directory / name
            if stale != pth and (stale.exists() or stale.is_symlink()):
                stale.unlink()
                changed.append(stale)
    return changed


def site_dirs():
    user = user_site()
    purelib = Path(sysconfig.get_paths()["purelib"])
    return (user, purelib) if site.ENABLE_USER_SITE else (purelib, user)
