"""The helpers of tests/engine/schemes.py."""
import pytest

from singlepane.engine import scheme_check, settings
from singlepane.engine.scheme import Scheme
from tests.engine import schemes
from tests.engine.test_run import LOADED, REPOSITORY


def test_linear_builds_a_scheme_that_passes_scheme_check():
    built = schemes.linear("w", ("take task", "branch", "worker", "owner yes on push", "push"),
                           per={"commit": ("push",)}, on={"push: moved": "worker"}, again_when="head")
    assert isinstance(built, Scheme) and built.start == "take task"
    problems = scheme_check.check(built, settings.SettingsLive(LOADED, REPOSITORY))
    assert problems == [], problems
    assert built.nodes["push"].per == ("commit",) and built.again_when == "head"
    assert [(e.from_, e.to) for e in built.edges if e.when == "result == 'moved'"] == [("push", "worker")]


def test_linear_ends_done_and_stopped():
    built = schemes.linear("w", ("take task",))
    assert built.nodes["done"].kind == "end" and built.nodes["stopped"].kind == "end"
    assert built.nodes["take task"].args == {"status": "taken"}


def test_minimal_loads_through_settings(tmp_path):
    machine = tmp_path / "machine.toml"
    loaded = settings.load(None, machine_file=machine, machine_text=schemes.minimal("tiny"))
    assert loaded.is_scheme(None, "tiny") and set(loaded.scheme(None, "tiny").nodes) == {"done"}


def test_minimal_overrides_are_leaf_values(tmp_path):
    machine = tmp_path / "machine.toml"
    loaded = settings.load(None, machine_file=machine, machine_text=schemes.minimal("tiny", prefix="t-", id_pattern="[0-9]+"))
    assert loaded.workflow_value(None, "tiny", "prefix") == "t-"
