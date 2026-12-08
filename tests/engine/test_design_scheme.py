"""The design workflow (tests/schemes/design.toml) driven by the simulator (tests/engine/simulate.py) with stubbed roles, command and action."""
import copy
import tomllib
from pathlib import Path

import pytest

from singlepane.engine import run as engine_run
from singlepane.engine.decisions import Ask, End
from singlepane.engine.ports import Facts, Task
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_check import check, needs_host
from tests.engine import simulate

TABLE = tomllib.loads((Path(__file__).parents[1] / "schemes" / "design.toml").read_text())


class StubLive:
    def __init__(self, owner_yes=False):
        self.owner_yes = owner_yes

    def passes(self, role):
        return frozenset()

    def rounds(self, role):
        return None

    def setting(self, key):
        return ("true" if self.owner_yes else "false") if key == "design.owner_yes" else None

    def setting_known(self, key):
        return key == "design.owner_yes"

    def verdicts(self, role):
        return {"architect": ("done",), "critic": ("go", "no_go")}.get(role, ())

    def writes_code(self, role):
        return False


@pytest.fixture(autouse=True)
def stub_action(monkeypatch):
    stub = engine_run.Action("tracker", None, None, ("create",), "", "", frozenset({"ok"}))
    monkeypatch.setitem(engine_run.ACTIONS, "create_tasks", stub)


def scheme():
    return parse("design", copy.deepcopy(TABLE))


FACTS = Facts(task=Task(1, "a design", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)


def play(script, owner_yes=False, limit=200):
    return simulate.run(scheme(), script, StubLive(owner_yes), FACTS, limit)


def nodes(sim):
    return [e["step"] for e in sim.journal]


def no_go(topic):
    return {"result": "no_go", "data": {"topic": topic}}


def test_the_design_scheme_passes_scheme_check():
    assert check(scheme(), StubLive()) == []
    assert "create" in needs_host(scheme())


def test_it_loops_architect_check_critic_until_go():
    sim = play({"architect": ["done"] * 3, "plan-check": ["ok"] * 3, "critic": [no_go("a"), no_go("b"), "go"],
                "make tasks": ["ok"]})
    assert sim.final == End("designed")
    assert nodes(sim) == ["architect", "plan-check", "critic"] * 3 + ["make tasks"]


def test_it_hits_its_limit_and_asks_the_owner():
    script = {"architect": ["done"] * 4, "plan-check": ["failed"] * 3 + ["ok"], "critic": ["go"], "make tasks": ["ok"]}
    sim = play(script)
    assert sim.final == Ask("stuck", {"one more round": "", "stop": ""})
    assert nodes(sim) == ["architect", "plan-check"] * 3
    more = play({**script, "stuck": ["one more round"]})
    assert nodes(more)[6:8] == ["stuck", "architect"] and more.final == End("designed")
    again = play({"architect": ["done"] * 6, "plan-check": ["failed"] * 6, "stuck": ["one more round"]})
    assert again.final.step == "stuck" and nodes(again).count("plan-check") == 6
    assert play({**script, "stuck": ["stop"]}).final == End("stopped")


def test_repeats_asks_early():
    sim = play({"architect": ["done"] * 2, "plan-check": ["ok"] * 2, "critic": [no_go("same"), no_go("same")]})
    assert sim.final.step == "stuck"
    assert nodes(sim) == ["architect", "plan-check", "critic"] * 2


def test_a_setting_guarded_ask():
    script = {"architect": ["done"], "plan-check": ["ok"], "critic": ["go"], "make tasks": ["ok"]}
    asked = play(script, owner_yes=True)
    assert asked.final.step == "owner yes"
    assert play({**script, "owner yes": ["yes"]}, owner_yes=True).final == End("designed")
    assert play(script, owner_yes=False).final == End("designed")


def test_the_simulation_is_pure():
    script = {"architect": ["done"] * 2, "plan-check": ["ok"] * 2, "critic": [no_go("a"), "go"], "make tasks": ["ok"]}
    before = copy.deepcopy(script)
    first, second = play(script), play(script)
    assert first.journal == second.journal and first.final == second.final
    assert script == before


def test_the_limit_stops_the_loop():
    sim = play({"architect": ["done"] * 9, "plan-check": ["ok"] * 9, "critic": [no_go(str(i)) for i in range(9)]}, limit=5)
    assert len(sim.journal) <= 5
