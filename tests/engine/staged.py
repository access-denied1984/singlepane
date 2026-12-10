"""The staged schemes (`tests/schemes/`) decided by the interpreter over the shipped settings."""
from vataga import shipped as shipped_dir
import tomllib
from functools import lru_cache
from pathlib import Path

from vataga.engine import interpret, scheme, scheme_check, settings
from vataga.engine.ports import Facts

SCHEMES = {name: Path(__file__).parents[1] / "schemes" / f"{name.replace(' ', '_')}.toml"
           for name in ("mention", "pr review", "pr comments", "task local", "epic local", "epic", "task")}


class StagedLive:
    """`replay.Live` over the shipped settings: the roles' `passes`, `rounds`, `verdicts`, `writes_code` and the repository defaults."""

    def __init__(self, settings):
        self.settings = settings

    def passes(self, role):
        return frozenset(self.settings.value(f"roles.{role}.passes", []))

    def rounds(self, role):
        return self.settings.value(f"roles.{role}.rounds")

    def setting(self, key):
        return self.settings.repository_value("", key)

    def setting_known(self, key):
        return f"repository_defaults.{key}" in self.settings.values

    def verdicts(self, role):
        return tuple(self.settings.value(f"roles.{role}.verdicts", []))

    def writes_code(self, role):
        return bool(self.settings.value(f"roles.{role}.writes_code", False))


def shipped():
    """The settings of the shipped layer alone: no machine file, no repository."""
    return settings.load(None, Path("/nonexistent/machine.toml"), shipped=shipped_dir.DIR)


def live():
    return StagedLive(shipped())


class SchemeCandidate:
    """A scheme that does not pass `scheme_check` (an error) fails the load."""

    def __init__(self, path_by_workflow: dict[str, Path]):
        self.path_by_workflow = dict(path_by_workflow)
        self.live = live()
        self._schemes = lru_cache(maxsize=None)(self._load)

    def _load(self, workflow):
        table = tomllib.loads(Path(self.path_by_workflow[workflow]).read_text(encoding="utf-8"))["workflows"][workflow]
        loaded = scheme.parse(workflow, table)
        errors = [p for p in scheme_check.check(loaded, self.live) if p.level == "error"]
        if errors:
            raise ValueError("; ".join(f"{p.path}: {p.key}: {p.message}" for p in errors))
        return loaded

    def decide(self, workflow: str, facts: Facts, entries: list[dict]):
        return interpret.decide(self._schemes(workflow), facts, entries, self.live)
