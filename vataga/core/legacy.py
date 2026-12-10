"""The old name of the project, `singlepane`: what still answers to it for one transition period.

* the command `singlepane` (`deprecated_main`) prints a notice and runs `vataga`;
* an environment variable `SINGLEPANE_<X>` is read when `VATAGA_<X>` is not set (`get`);
* a folder `.../singlepane` is read when `.../vataga` does not exist (`folder`);
* a file under such a folder is read from the old one when it is missing in the new (`file`).

Each fallback is logged once per process (to the logging the process sets up; a command line stays silent, so that a hook's output is not changed). Nothing else keeps the old name.
"""
import logging
import sys
from pathlib import Path

OLD, NEW = "singlepane", "vataga"
LOG = logging.getLogger("vataga.legacy")
LOG.addHandler(logging.NullHandler())      # a command and a hook stay silent on stderr; the daemon's logging shows the notice
_told = set()


def reset():
    """Forgets what was logged, so that the next fallback is logged again (tests)."""
    _told.clear()


def _once(key, text):
    if key not in _told:
        _told.add(key)
        LOG.warning(text)


def get(environ, name, default=None):
    """`environ[name]` (a `VATAGA_*` name), else the value of its old `SINGLEPANE_*` name, else `default`."""
    prefix = NEW.upper() + "_"
    if not name.startswith(prefix):
        raise ValueError(f"{name} is not a {prefix}* name")
    if name in environ:
        return environ[name]
    old = OLD.upper() + "_" + name[len(prefix):]
    if old in environ:
        _once(old, f"{old} is the old name of {name}: set {name}")
        return environ[old]
    return default


def folder(path):
    """`path` (a folder or file named `vataga`, or inside one), else the same place under the old name when only that exists."""
    path = Path(path)
    if path.exists():
        return path
    old = path.with_name(OLD) if path.name == NEW else path
    if old is path:
        return path
    if old.exists():
        _once(str(old), f"{old} is the old folder of {path}: move it to {path}")
        return old
    return path


def file(path, create=False):
    """`path` (a file in or under a folder named `vataga`), else the same file under the old folder name when only that exists.
    Nothing is created, so a file that is only looked for does not make a new folder hide the old one from `folder`.
    With `create` (the file is about to be written when missing) the old place is also returned when the file is in neither folder
    but only the old folder exists: a new file must not make a new folder that hides the old one."""
    path = Path(path)
    if path.exists() or NEW not in path.parts:
        return path
    index = len(path.parts) - 1 - path.parts[::-1].index(NEW)
    old = Path(*path.parts[:index], OLD, *path.parts[index + 1:])
    if old.exists():
        _once(str(old), f"{old} is the old place of {path}: move it to {path}")
        return old
    if create and not Path(*path.parts[:index + 1]).exists() and Path(*path.parts[:index], OLD).exists():
        _once(str(old), f"{Path(*path.parts[:index], OLD)} is the old folder of {Path(*path.parts[:index + 1])}: {path.name} is made there")
        return old
    return path


def deprecated_main(argv=None):
    """The command `singlepane`: says it is replaced, then does what `vataga` does."""
    print(f"{OLD} is deprecated and will be removed: use `{NEW}` (same arguments)", file=sys.stderr)
    from .. import cli
    return cli.main(argv)
