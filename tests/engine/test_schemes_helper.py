"""The helpers of tests/engine/schemes.py."""
from vataga import shipped
import pytest

from vataga.engine import scheme_check, settings
from vataga.engine.scheme import Scheme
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
    loaded = settings.load(None, machine_file=machine, machine_text=schemes.minimal("tiny"), shipped=shipped.DIR)
    assert loaded.is_scheme(None, "tiny") and set(loaded.scheme(None, "tiny").nodes) == {"done"}


def test_minimal_overrides_are_leaf_values(tmp_path):
    machine = tmp_path / "machine.toml"
    loaded = settings.load(None, machine_file=machine, machine_text=schemes.minimal("tiny", prefix="t-", id_pattern="[0-9]+"), shipped=shipped.DIR)
    assert loaded.workflow_value(None, "tiny", "prefix") == "t-"


def test_cut_takes_gates_nodes_and_interrupts_from_the_shipped_scheme():
    shipped = LOADED.scheme(REPOSITORY, "task local")
    built = schemes.cut(shipped, ("merge base", "merge locally"), gates=("checkout gate",), nodes=("blocked",), interrupts=("blocked",))
    assert built.nodes["checkout gate"] == shipped.nodes["checkout gate"] and "blocked" in built.nodes
    assert [(e.from_, e.to) for e in built.edges if e.when == "passed()"][0] == ("merge base", "checkout gate")      # the chain runs through the gate
    assert [e.to for e in built.edges_from("checkout gate")] == ["merge locally"]
    assert [i.id for i in built.interrupts if i.id == "blocked"] == ["blocked"]
    problems = [p for p in scheme_check.check(built, settings.SettingsLive(LOADED, REPOSITORY)) if p.level == "error"]
    assert problems == [], problems
