"""A staged scheme as a golden candidate: the TOML of `schemes/` decided by the scheme engine, compared with the old engine (task 18)."""
import tomllib
from functools import lru_cache
from pathlib import Path

from singlepane.engine import interpret, scheme, scheme_check
from singlepane.engine.ports import Facts
from tests.engine.golden import compare, oracle

SCHEMES = {name: Path(__file__).parent / "schemes" / f"{name}.toml" for name in ("mention", "pr review", "pr comments", "task local", "epic local", "epic", "task")}
NOT_COMPARED = ("task",)      # no comparison with the old engine (decision 2026-12-08): staged, never a golden candidate


class OracleLive:
    """`replay.Live` over the frozen settings: the roles' `passes`, `rounds`, `verdicts`, `writes_code` and the repository defaults."""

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


def live():
    return OracleLive(oracle.settings())


class SchemeCandidate:
    """Implements `compare.Candidate`; a scheme that does not pass `scheme_check` (an error) fails the load."""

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

    def decide(self, workflow: str, facts: Facts, entries: list[dict]) -> compare.Outcome:
        return compare.outcome_of(interpret.decide(self._schemes(workflow), facts, entries, self.live))


def register(workflow, path):
    compare.CANDIDATES[workflow] = SchemeCandidate({workflow: path})


def register_staged():
    for workflow, path in SCHEMES.items():
        if workflow not in NOT_COMPARED:
            register(workflow, path)


register_staged()
