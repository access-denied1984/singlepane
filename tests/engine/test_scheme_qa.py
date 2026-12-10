"""Role `qa` in the shipped schemes `task` and `task local` (defaults.toml): where the gate sends a task, and how the walk's results route."""
from vataga import shipped
import pytest

from vataga.engine import interpret, run, scheme_check, settings
from vataga.engine.ports import Task
from tests.engine.cases import CHECKED, EARLY, PR, e, facts

LOADED = settings.load(None, machine_text="", shipped=shipped.DIR)
LIVE = settings.SettingsLive(LOADED, "")
LABELLED = Task(1, "a task", "open", None, labels=("qa",))
OTHER = Task(1, "a task", "open", None, labels=("bug",))
FINDINGS = {"findings": [{"title": "t", "body": "b", "scenario": "s", "step": "a step"}]}
LOCAL = EARLY[:3] + [e("worker", "done", "h1"), e("reviewer", "go", "h1"), e("checks", "passed", "h1")]


def decide(found, journal, workflow="task"):
    decision = interpret.decide(LOADED.scheme(None, workflow), found, journal, LIVE)[0]
    return (type(decision).__name__, getattr(decision, "name", None) or getattr(decision, "step", None) or getattr(decision, "reason", None))


def qa_facts(task=LABELLED, **kw):
    return facts(task=task, **kw)


def test_task_with_qa_label_visits_qa_after_open_pr():
    assert decide(qa_facts(**PR), CHECKED) == ("Step", "qa")
    assert decide(qa_facts(pr=None), CHECKED) == ("Step", "open PR")
    assert decide(qa_facts(**PR), CHECKED + [e("open PR", "ok", "h1")]) == ("Step", "qa")


def test_task_without_label_skips_qa():
    assert decide(qa_facts(OTHER, **PR), CHECKED) == ("Wait", "owner yes on merge")
    assert decide(qa_facts(OTHER, **PR), CHECKED + [e("open PR", "ok", "h1")]) == ("Wait", "owner yes on merge")


def test_a_pass_goes_on_to_the_owner():
    assert decide(qa_facts(**PR), CHECKED + [e("qa", "pass", "h1")]) == ("Wait", "owner yes on merge")


def test_qa_fail_returns_to_worker_with_findings_in_history():
    journal = CHECKED + [e("qa", "fail", "h1", data=FINDINGS)]
    assert decide(qa_facts(**PR), journal) == ("Step", "worker")
    seen = run.history(journal, "worker")
    assert "- qa: fail" in seen and FINDINGS["findings"][0]["title"] in seen and FINDINGS["findings"][0]["body"] in seen


def test_new_head_reruns_qa():
    journal = CHECKED + [e("qa", "pass", "h1")]
    again = journal + [e("worker", "done", "h2"), e("push", "ok", "h2"), e("reviewer", "go", "h2"), e("checks", "passed", "h2")]
    assert decide(qa_facts(head="h2", **PR), journal) == ("Step", "reviewer")
    assert decide(qa_facts(head="h2", **PR), again) == ("Step", "qa")


def test_qa_round_limit_asks():
    assert decide(qa_facts(**PR), CHECKED + [e("qa", "fail", "h1")] * 3) == ("Ask", "qa: round limit")


def recorded(journal):
    """What the conditions of the scheme read of `journal`: the failure of `qa` is still its result, and it has not passed, after the owner's answer."""
    scheme = LOADED.scheme(None, "task")
    env = interpret.Env(qa_facts(**PR), interpret.replay(scheme, interpret.current_round(scheme, qa_facts(**PR), journal)[0], LIVE))
    return interpret._true("result('qa') == 'fail' && !passed('qa')", env)


def test_accept_goes_to_owner_yes_recording_failure():
    journal = CHECKED + [e("qa", "fail", "h1")] * 3 + [e("qa", "round limit", "h1", "owner", answer="accept")]
    assert decide(qa_facts(**PR), journal) == ("Wait", "owner yes on merge")
    assert recorded(journal) is True
    more = CHECKED + [e("qa", "fail", "h1")] * 3 + [e("qa", "round limit", "h1", "owner", answer="one more round")]
    assert decide(qa_facts(**PR), more) == ("Step", "qa")
    stopped = CHECKED + [e("qa", "fail", "h1")] * 3 + [e("qa", "round limit", "h1", "owner", answer="stop")]
    assert decide(qa_facts(**PR), stopped) == ("End", "stop")


def test_task_local_qa_after_checks():
    assert decide(qa_facts(), LOCAL, "task local") == ("Step", "qa")
    assert decide(qa_facts(OTHER), LOCAL, "task local") == ("Wait", "owner yes on merge")
    assert decide(qa_facts(), LOCAL + [e("qa", "fail", "h1")], "task local") == ("Step", "worker")
    assert decide(qa_facts(), LOCAL + [e("qa", "pass", "h1")], "task local") == ("Wait", "owner yes on merge")
    assert decide(qa_facts(), LOCAL + [e("qa", "fail", "h1")] * 3, "task local") == ("Ask", "qa: round limit")


def test_no_scenario_asks():
    assert decide(qa_facts(**PR), CHECKED + [e("qa", "no scenario", "h1")]) == ("Ask", "qa: no scenario")
    assert decide(qa_facts(), LOCAL + [e("qa", "no scenario", "h1")], "task local") == ("Ask", "qa: no scenario")


@pytest.mark.parametrize("workflow, facts_, base", [("task", dict(PR), CHECKED), ("task local", {}, LOCAL)])
def test_invalid_verdict_reruns_once_then_asks(workflow, facts_, base):
    first = base + [e("qa", "invalid verdict", "h1")]
    assert decide(qa_facts(**facts_), first, workflow) == ("Step", "qa again")
    assert decide(qa_facts(**facts_), first + [e("qa again", "invalid verdict", "h1")], workflow) == ("Ask", "qa: invalid verdict")
    assert decide(qa_facts(**facts_), first + [e("qa again", "fail", "h1")], workflow) == ("Step", "worker")
    assert decide(qa_facts(**facts_), first + [e("qa again", "pass", "h1")], workflow)[1] == "owner yes on merge"
    assert decide(qa_facts(**facts_), first + [e("qa again", "no scenario", "h1")], workflow) == ("Ask", "qa: no scenario")


@pytest.mark.parametrize("workflow", ["task", "task local"])
def test_scheme_check_passes(workflow):
    scheme = LOADED.scheme(None, workflow)
    assert [p for p in scheme_check.check(scheme, LIVE) if p.level == "error"] == []
    assert {"qa", "qa again", "qa gate"} <= set(scheme.nodes) and scheme.nodes["qa"].per == ("head",)
    assert (scheme.nodes["qa"].max_visits, scheme.nodes["qa again"].max_visits) == (3, 1)
    assert LIVE.writes_code("qa") is False and LIVE.passes("qa") == frozenset({"pass"})


def test_names_test_still_passes():
    """The names test of #380, with its rule for the role `qa`, runs here too."""
    from tests.engine import test_names_in_decide
    test_names_in_decide.test_no_engine_module_but_settings_names_the_role_qa()
    for module in (test_names_in_decide.interpret, settings):
        test_names_in_decide.test_interpret_and_settings_hold_no_step_event_or_action_name(module)
