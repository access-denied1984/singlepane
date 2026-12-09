"""The QA verdict check (C6): what makes the data of a role with `check = "walk"` an `invalid verdict`."""
import pytest

from singlepane.engine import checks, run, settings
from singlepane.engine.walk import verdict as qa_verdict
from singlepane.engine.ports import Task
from singlepane.engine.walk.scenarios import Scenario, Step
from tests.engine import test_live_check as live_check
from tests.engine import test_qa_prompt as prompt
from tests.engine import test_run as base

SELECTED = [Scenario("power", "body", [Step("Given", "a calculator"), Step("When", "2 is raised to 3"),
                                       Step("Then", "it shows 8"), Step("Then", "the history has it")])]


def result(step, found="pass", evidence="seen on screen"):
    return {"step": step, "result": found, "evidence": evidence}


def report(*steps, name="power", findings=()):
    steps = steps or (result("Then it shows 8"), result("Then the history has it"))
    return {"scenarios": [{"scenario": name, "steps": list(steps)}], "findings": list(findings)}


def finding(step="Then it shows 8", scenario="power"):
    return {"title": "wrong power", "body": "shows 6", "scenario": scenario, "step": step}


def test_valid_pass():
    assert qa_verdict.problems("pass", report(), SELECTED) == []


def test_step_is_matched_without_its_keyword_too():
    assert qa_verdict.problems("pass", report(result("it shows 8"), result("the history has it")), SELECTED) == []


def test_a_step_with_a_table_is_matched_however_it_is_indented():
    selected = [Scenario("power", "body", [Step("Then", "it shows\n| 8 |")])]
    assert qa_verdict.problems("pass", report(result("Then it shows\n    | 8 |")), selected) == []


def test_pass_missing_then_invalid():
    found = qa_verdict.problems("pass", report(result("Then it shows 8")), SELECTED)
    assert any("the history has it" in p for p in found)


def test_the_same_then_twice_needs_two_results():
    selected = [Scenario("power", "body", [Step("Then", "it shows 8")])] * 2
    assert qa_verdict.problems("pass", report(result("Then it shows 8")), selected)
    assert qa_verdict.problems("pass", report(result("Then it shows 8"), result("Then it shows 8")), selected) == []


def test_missing_scenario_invalid():
    assert any("power" in p for p in qa_verdict.problems("pass", {"scenarios": [], "findings": []}, SELECTED))


def test_scenario_twice_invalid():
    data = report()
    data["scenarios"] *= 2
    assert any("2 times" in p for p in qa_verdict.problems("pass", data, SELECTED))


@pytest.mark.parametrize("found", ["fail", "not run"])
def test_pass_with_failed_step_invalid(found):
    data = report(result("Then it shows 8", found), result("Then the history has it"), findings=[finding()])
    assert any(found in p for p in qa_verdict.problems("pass", data, SELECTED))


def test_pass_with_a_failed_step_that_is_no_then_invalid():
    data = report(result("When 2 is raised to 3", "fail"), result("Then it shows 8"), result("Then the history has it"))
    assert qa_verdict.problems("pass", data, SELECTED)


@pytest.mark.parametrize("found", ["fail", "not run"])
def test_fail_without_finding_invalid(found):
    steps = (result("Then it shows 8", found), result("Then the history has it"))
    assert any("finding" in p for p in qa_verdict.problems("fail", report(*steps), SELECTED))
    other = report(*steps, findings=[finding("Then the history has it")])
    assert qa_verdict.problems("fail", other, SELECTED)
    assert qa_verdict.problems("fail", report(*steps, findings=[finding("it shows 8")]), SELECTED) == []


@pytest.mark.parametrize("evidence", ["", "  \n", None, 7])
def test_empty_evidence_invalid(evidence):
    data = report(result("Then it shows 8", evidence=evidence), result("Then the history has it"))
    assert any("evidence" in p for p in qa_verdict.problems("pass", data, SELECTED))


@pytest.mark.parametrize("found", ["passed", None, []])
def test_unknown_step_result_invalid(found):
    data = report(result("Then it shows 8", found), result("Then the history has it"))
    assert qa_verdict.problems("pass", data, SELECTED)


def test_unknown_scenario_invalid():
    data = report()
    data["scenarios"].append({"scenario": "roots", "steps": []})
    assert any("roots" in p for p in qa_verdict.problems("pass", data, SELECTED))


@pytest.mark.parametrize("data", [None, "ok", [], {}, {"scenarios": "all", "findings": []},
                                  {"scenarios": [1], "findings": []},
                                  {"scenarios": [{"scenario": [], "steps": []}], "findings": []},
                                  {"scenarios": [{"scenario": "power", "steps": [1]}], "findings": []},
                                  {**report(), "findings": None},
                                  {**report(), "findings": [{"title": "t"}]}])
def test_malformed_data_invalid(data):
    assert qa_verdict.problems("pass", data, SELECTED)


def reviewer_result(tmp_path, listed, data, body=prompt.BODY, verdict="go", change_body=None, extra=""):
    """The journalled entry of a reviewer that answers `verdict` and `data`; `listed`: it has the walk check."""
    world = base.World(tmp_path)
    agent = live_check.EnvAgent(world, {"worker": [("done", {})], "reviewer": [(verdict, data)]})
    bodies = [body]

    class Tracker(base.Tracker):
        def task(self, number):
            return Task(number, "calc: add power", "open", self.w.status, "https://t/7", bodies[-1])

    if change_body is not None:
        agent.effects["reviewer"] = lambda folder, w: bodies.append(change_body)
    loaded = prompt.load(tmp_path, (prompt.LISTED if listed else "") + extra)
    engine = run.Engine(loaded, base.REPOSITORY, Tracker(world), base.Host(world), base.Git(world), agent,
                        state=tmp_path / "state", choose=base.PICK)
    for _ in range(14):
        outcome = base.engine_step(engine)
        if outcome.decision.name == "reviewer" and outcome.result != "started":
            return [e for e in base.journal(tmp_path).read() if e.get("step") == "reviewer"][-1]
    raise AssertionError("the reviewer never ended")


WALK = {"scenarios": [{"scenario": "body walk", "steps": [result("Then it shows 8")]}], "findings": []}


def test_a_listed_role_with_an_incomplete_walk_ends_invalid_verdict(tmp_path):
    entry = reviewer_result(tmp_path, True, {"scenarios": [], "findings": []})
    assert entry["result"] == "invalid verdict"
    assert list(entry["data"]) == ["problems"] and "body walk" in entry["data"]["problems"][0]


def test_a_listed_role_with_a_whole_walk_keeps_its_verdict(tmp_path):
    entry = reviewer_result(tmp_path, True, WALK)
    assert (entry["result"], entry["data"]) == ("go", WALK)


def test_the_walk_is_checked_against_the_scenarios_the_role_was_started_with(tmp_path):
    changed = "## QA\nScenario: another\n  Then something else\n"
    assert reviewer_result(tmp_path, True, WALK, change_body=changed)["result"] == "go"


def test_role_not_in_qa_roles_not_checked(tmp_path):
    assert reviewer_result(tmp_path, False, {"note": "fine"})["result"] == "go"


def test_a_bare_text_that_is_also_another_step_does_not_stand_for_the_then():
    selected = [Scenario("power", "body", [Step("Given", "the light is on"), Step("Then", "the light is on")])]
    assert qa_verdict.problems("pass", report(result("the light is on")), selected)
    assert qa_verdict.problems("pass", report(result("Then the light is on")), selected) == []


def test_a_listed_role_that_failed_keeps_failed_and_its_reason(tmp_path):
    entry = reviewer_result(tmp_path, True, {"reason": "agent exited with code 1"}, verdict="failed")
    assert (entry["result"], entry["data"]) == ("failed", {"reason": "agent exited with code 1"})


def hiding(tmp_path, value):
    """The settings that give the reviewer a live-check variable holding `value`."""
    (tmp_path / "token").write_text(value + "\n")
    return live_check.live(tmp_path, env=f'TOKEN = "{{file:{tmp_path / "token"}}}"\n', roles='["reviewer"]')


def test_a_live_check_value_in_a_scenario_is_not_journalled(tmp_path):
    reviewer_result(tmp_path, True, WALK, extra=hiding(tmp_path, "calculator"))
    walk = next(e["check"] for e in base.journal(tmp_path).read() if "check" in e)
    assert "calculator" not in str(walk) and "***" in str(walk)


@pytest.mark.parametrize("value", ["en", "Then", "name", "text", "scenarios"])
def test_a_live_check_value_leaves_the_shape_of_the_walk(tmp_path, value):
    nothing = {"scenarios": [], "findings": []}
    entry = reviewer_result(tmp_path, True, nothing, extra=hiding(tmp_path, value))
    assert entry["result"] == "invalid verdict"
    walk = next(e["check"] for e in base.journal(tmp_path).read() if "check" in e)
    assert [step["keyword"] for step in walk["scenarios"][0]["steps"]] == ["Given", "When", "Then"]
