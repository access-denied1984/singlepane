"""The settings the old decider reads, over `defaults_frozen.toml` alone (no layers, no validation).

`FrozenSettings` has the methods the old `Workflow.from_settings` and `waits_of` call, copied from `Settings` of
`singlepane/engine/settings.py`; `END` and `FAILED` are the two constants the old decider imported from `settings` and `agent`."""
import tomllib
from pathlib import Path

END = "end"
FAILED = "failed"
DEFAULTS = Path(__file__).with_name("defaults_frozen.toml")


def flatten(table, at=()):
    """`{dotted path: (value, segments)}` of the leaves: a table is recursed into, a list or scalar is a leaf, and so is
    a value under an `on` table (`{ ask = {...} }` is the leaf of its route)."""
    out = {}
    for key, value in table.items():
        here = (*at, key)
        if isinstance(value, dict) and at[-1:] != ("on",):
            out.update(flatten(value, here))
        else:
            out[".".join(here)] = (value, here)
    return out


class FrozenSettings:
    def __init__(self, text=None):
        found = flatten(tomllib.loads(DEFAULTS.read_text() if text is None else text))
        self.values = {path: value for path, (value, _) in found.items()}
        self.segments = {path: parts for path, (_, parts) in found.items()}

    def value(self, path, default=None):
        return self.values[path] if path in self.values else default

    def repository_value(self, repository, key):
        return self.value(f"repositories.{repository}.{key}", self.value(f"repository_defaults.{key}"))

    def workflow_value(self, repository, workflow, key, default=None):
        paths = (f"repositories.{repository}.workflows.{workflow}.{key}", f"workflows.{workflow}.{key}")
        for path in paths:
            if path in self.values:
                return self.values[path]
        found = {}
        for path in reversed(paths):
            found.update(self.table(path))
        return found or default

    def table(self, path):
        prefix = f"{path}."
        return {key[len(prefix):]: value for key, value in self.values.items() if key.startswith(prefix)}

    def names(self, table):
        seen = []
        for path in self.values:
            parts = self.segments[path]
            name = parts[1] if len(parts) > 1 else None
            if parts[0] == table and name not in seen:
                seen.append(name)
        return seen
