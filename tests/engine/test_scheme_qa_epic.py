"""Role `qa` in the shipped schemes `epic` and `epic local` (defaults.toml): where the gate sends an epic, and how a failure becomes tasks."""
import pytest

from singlepane.engine import interpret, scheme_check, settings
from singlepane.engine.ports import Epic, Facts
from tests.engine.golden.cases import e

FINDINGS = {"findings": [{"title": "t", "body": "b", "scenario": "s", "step": "a step"}]}
WITH = Epic("10", "an epic", "open", "queue", body="intro\n\n## QA\n\n- a scenario\n")
WITHOUT = Epic("10", "an epic", "open", "queue", body="intro\n\n## Notes\n\ntext\n")
REMOTE = [e("epic branch", "ok"), e("merge base", "ok"), e("push", "ok", "h1"), e("checks", "passed", "h1")]
LOCAL = [e("epic branch", "ok"), e("merge base", "ok"), e("checks", "passed", "h1")]
FLOWS = {"epic": (REMOTE, dict(pr=7), [e("open PR", "ok")]), "epic local": (LOCAL, dict(pr=None), [])}
READY = dict(members_open=(11,), members_in=(11,))


def loaded(text=""):
    got = settings.load(None, machine_text=text)
    return got, settings.SettingsLive(got, "")


def decide(workflow, subject, journal, text="", **kw):
    got, live = loaded(text)
    found = Facts(**{**dict(task=None, subject=subject, head="h1", base="master", checks="passed", closed=False, epic_branch_ready=True),
                     **READY, **FLOWS[workflow][1], **kw})
    decision = interpret.decide(got.scheme(None, workflow), found, journal, live)[0]
    return (type(decision).__name__, getattr(decision, "name", None) or getattr(decision, "step", None) or getattr(decision, "reason", None))


@pytest.fixture(params=["epic", "epic local"])
def flow(request):
    base, _, opened = FLOWS[request.param]
    return request.param, base + opened


def test_epic_with_qa_section_visits_qa(flow):
    workflow, base = flow
    assert decide(workflow, WITH, base) == ("Step", "qa")
    assert decide(workflow, WITHOUT, base) == ("Wait", "owner yes on merge")
    assert decide(workflow, WITH, base + [e("qa", "pass", "h1")]) == ("Wait", "owner yes on merge")


def test_epic_with_a_pr_already_open_visits_qa():
    assert decide("epic", WITH, REMOTE) == ("Step", "qa")


def test_fail_asks_then_add_tasks_then_waits_in_branch(flow):
    workflow, base = flow
    failed = base + [e("qa", "fail", "h1", data=FINDINGS)]
    assert decide(workflow, WITH, failed) == ("Ask", "qa: fail")
    answered = failed + [e("qa", "fail", "h1", "owner", answer="create tasks")]
    assert decide(workflow, WITH, answered) == ("Step", "add tasks")
    made = answered + [e("add tasks", "ok", "h1")]
    assert decide(workflow, WITH, made, members_open=(11, 12), members_in=(11,)) == ("Wait", "qa: tasks gate")
    assert decide(workflow, WITH, made, members_open=(11, 12), members_in=(11, 12), head="h2") == ("Step", "checks")


def test_a_finding_standing_alone_does_not_hold_the_tasks_gate(flow):
    workflow, base = flow
    made = base + [e("qa", "fail", "h1", data=FINDINGS), e("qa", "fail", "h1", "owner", answer="create tasks"), e("add tasks", "ok", "h1")]
    # a parent = "none" task is no member of the epic: the members are the same as before the findings
    assert decide(workflow, WITH, made, members_open=(11,), members_in=(11,), head="h2") == ("Step", "checks")


def test_other_answers_close_or_stop(flow):
    workflow, base = flow
    failed = base + [e("qa", "fail", "h1", data=FINDINGS)]
    assert decide(workflow, WITH, failed + [e("qa", "fail", "h1", "owner", answer="close anyway")]) == ("Wait", "owner yes on merge")
    assert decide(workflow, WITH, failed + [e("qa", "fail", "h1", "owner", answer="stop")]) == ("End", "stop")


def test_new_epic_head_reruns_qa(flow):
    workflow, base = flow
    passed = base + [e("qa", "pass", "h1")]
    again = passed + [e("checks", "passed", "h2")]
    assert decide(workflow, WITH, passed, head="h2")[1] != "qa"
    assert decide(workflow, WITH, again, head="h2") == ("Step", "qa")


def test_add_tasks_none_asks(flow):
    workflow, base = flow
    journal = base + [e("qa", "fail", "h1"), e("qa", "fail", "h1", "owner", answer="create tasks"), e("add tasks", "none", "h1")]
    assert decide(workflow, WITH, journal) == ("Ask", "qa: no tasks")


def test_owner_edge_skips_ask(flow):
    workflow, base = flow
    text = f'[workflows."{workflow}".edges."qa: fail"]\nto = "add tasks"\n'
    assert decide(workflow, WITH, base + [e("qa", "fail", "h1", data=FINDINGS)], text) == ("Step", "add tasks")


def test_invalid_verdict_reruns_once_then_asks(flow):
    workflow, base = flow
    first = base + [e("qa", "invalid verdict", "h1")]
    assert decide(workflow, WITH, first) == ("Step", "qa again")
    assert decide(workflow, WITH, first + [e("qa again", "invalid verdict", "h1")]) == ("Ask", "qa: invalid verdict")
    assert decide(workflow, WITH, first + [e("qa again", "fail", "h1")]) == ("Ask", "qa: fail")
    assert decide(workflow, WITH, first + [e("qa again", "pass", "h1")]) == ("Wait", "owner yes on merge")


@pytest.mark.parametrize("workflow", ["epic", "epic local"])
def test_scheme_check_passes(workflow):
    got, live = loaded()
    scheme = got.scheme(None, workflow)
    assert [p for p in scheme_check.check(scheme, live) if p.level == "error"] == []
    assert {"qa", "qa again", "qa gate", "add tasks", "qa: tasks gate"} <= set(scheme.nodes) and scheme.nodes["qa"].per == ("head",)
    assert scheme.nodes["add tasks"].args == {"from": "qa", "body_fields": ["body", "scenario", "step"]}
