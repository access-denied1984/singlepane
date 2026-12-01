"""Installing the harness without pip: a wrapper and a .pth file in an active site-packages directory.

The wrapper (named as the command that installed: ``singlepane`` or ``harness``) puts the clone on ``PYTHONPATH`` and
runs ``python -P -m singlepane``; the ``.pth`` file makes ``import singlepane`` (and the ``agent_harness`` alias) work
from any directory. Both are rewritten only when their text differs; the ``.pth`` of the old name is removed.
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
CONSOLE_SCRIPTS = ("singlepane", "harness")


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
    """True when both console scripts exist as files in `scripts_dir` (they are checked as files because the old and
    the new distribution share `harness`: removing the old one deletes it while the new one's metadata remains)."""
    return all((Path(scripts_dir) / name).exists() for name in CONSOLE_SCRIPTS)


def user_bin():
    return Path.home() / ".local" / "bin"


def user_site():
    return Path(site.getusersitepackages())


def wrapper_text(clone, python, command="singlepane"):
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


def install_without_pip(clone, python, bin_dir, site_dir, stale_site_dir=None, command="singlepane"):
    """Writes the wrapper named `command` and the .pth file, removes the old name's .pth file; returns the paths that
    changed (none on a repeated run)."""
    files = [(Path(bin_dir) / command, wrapper_text(clone, python, command), 0o755),
             (Path(site_dir) / PTH_NAME, f"{clone}\n", 0o644)]
    changed = [path for path, text, mode in files if _write(path, text, mode)]
    site_dirs_ = [Path(site_dir)] + ([Path(stale_site_dir)] if stale_site_dir is not None else [])
    for directory in site_dirs_:
        for name in (OLD_PTH_NAME, PTH_NAME):
            stale = directory / name
            if stale != files[1][0] and (stale.exists() or stale.is_symlink()):
                stale.unlink()
                changed.append(stale)
    return changed


def site_dirs():
    user = user_site()
    purelib = Path(sysconfig.get_paths()["purelib"])
    return (user, purelib) if site.ENABLE_USER_SITE else (purelib, user)
