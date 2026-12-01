"""Installing the harness without pip: a wrapper and a .pth file in an active site-packages directory.

The wrapper puts the clone on ``PYTHONPATH`` and runs ``python -P -m agent_harness``; the ``.pth`` file makes
``import agent_harness`` work from any directory. Both are rewritten only when their text differs.
"""
import os
import shlex
import subprocess
import site
import sys
import sysconfig
from pathlib import Path

PTH_NAME = "agent-harness.pth"


def have_pip(python):
    return subprocess.run([python, "-m", "pip", "--version"], capture_output=True, text=True).returncode == 0


def user_bin():
    return Path.home() / ".local" / "bin"


def user_site():
    return Path(site.getusersitepackages())


def wrapper_text(clone, python):
    return ("#!/bin/sh\n"
            f"PYTHONPATH={shlex.quote(str(clone))}${{PYTHONPATH:+:$PYTHONPATH}} export PYTHONPATH\n"
            f"exec {shlex.quote(str(python))} -P -m agent_harness \"$@\"\n")


def _write(path, text, mode):
    """True when the file was created or changed."""
    if path.is_file() and path.read_text() == text and (path.stat().st_mode & 0o777) == mode:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return True


def install_without_pip(clone, python, bin_dir, site_dir, stale_site_dir=None):
    """Writes the wrapper and the .pth file; returns the paths that changed (none on a repeated run)."""
    files = [(Path(bin_dir) / "harness", wrapper_text(clone, python), 0o755),
             (Path(site_dir) / PTH_NAME, f"{clone}\n", 0o644)]
    changed = [path for path, text, mode in files if _write(path, text, mode)]
    if stale_site_dir is not None:
        stale = Path(stale_site_dir) / PTH_NAME
        if stale != files[1][0] and (stale.exists() or stale.is_symlink()):
            stale.unlink()
            changed.append(stale)
    return changed


def site_dirs():
    user = user_site()
    purelib = Path(sysconfig.get_paths()["purelib"])
    return (user, purelib) if site.ENABLE_USER_SITE else (purelib, user)
