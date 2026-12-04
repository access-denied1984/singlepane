"""The repository handover, as the old code reads it: one key of the engine's machine file.

`[repositories.<name>] engine = "new"` in the machine's `engine.toml` (the file beside the `machine.toml` the command was
given by `--config`: `use` names it once at the command's start, the default machine file until then) says the engine
serves that repository, so the old code starts no work for it: no queue start, no PR fix, no event handled, no delivery.
This is a small reader of that one key, with no copy of the engine's settings (`singlepane/engine/settings.py` owns them).
A repository is found by its table name (the project's name), or by its `path` (the project's `repo`). A missing file hands
nothing over; one that is not valid TOML is an error (`ValueError`), never a silent "no": the old code must not start work
on a repository that may belong to the engine.
"""
import tomllib
from pathlib import Path

KEY = "engine"
NEW = "new"
current = None      # the machine file of the running command (`use`); None: the default one


def use(machine_file):
    """The machine file the running command loaded: every later `handed_over` reads the engine.toml beside it."""
    global current
    current = Path(machine_file) if machine_file else None


def read_tables(machine_file=None):
    """`{name: table}` of the repositories the engine's machine file hands over."""
    from ..engine.settings import ENGINE_FILE
    from ..settings import config   # imported here: the settings package itself imports the core
    machine_file = machine_file or current
    folder = Path(machine_file).parent if machine_file else config.machine_dir()
    file = folder / ENGINE_FILE
    if not file.is_file():
        return {}
    with file.open("rb") as handle:
        found = tomllib.load(handle).get("repositories", {})
    return {name: table for name, table in found.items() if isinstance(table, dict) and table.get(KEY) == NEW}


tables = read_tables      # tests replace this: none reads the engine.toml of the machine it runs on


def _same(path, repo):
    return Path(path).expanduser().resolve() == Path(repo).expanduser().resolve()


def handed_over(name, repo=None, machine_file=None):
    """Whether the engine serves the project `name` (whose clone is `repo`, when known)."""
    found = tables(machine_file)
    return name in found or (repo is not None and any("path" in table and _same(table["path"], repo) for table in found.values()))
