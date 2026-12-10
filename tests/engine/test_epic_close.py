"""The shipped workflow `epic close` (defaults.toml): an epic whose tasks merge one by one is closed when its last task is, after the walk of its QA scenarios
on the head of the target when it has a `## QA` section; what a `pass` and a `close anyway` count for is the epic's member set."""
from vataga import shipped
import pytest

from vataga.engine import interpret, scheme_check, settings
from vataga.engine.ports import Epic, Facts
from tests.engine.cases import e

WORKFLOW = "epic close"
LOADED = settings.load(None, machine_text="", shipped=shipped.DIR)
LIVE = settings.SettingsLive(LOADED, "")
QA = "## QA\n\nScenario: the page opens\n  Then it shows\n"
SET = "11:closed,12:closed"                 # the members of the epic when its last task is closed
GREW = "11:closed,12:closed,14:open"        # a task added meanwhile
GREW_CLOSED = "11:closed,12:closed,14:closed"
TARGET = "t1"                               # the head of the target that `checkout target` recorded
MOVED = "t2"                                # the target after the new tasks merged
FINDINGS = {"findings": [{"title": "t", "body": "b", "scenario": "s", "step": "a step"}]}


def facts(body=QA, members=SET, open_=(), head=None, **kw):
    subject = Epic("10", "an epic", "open", None, body=body)
    return Facts(task=None, head=head, base="master", pr=None, checks="none", closed=False, subject=subject, target="master",
                 members_open=tuple(open_), members_set=members, commit=head, **kw)


def read(found, journal, loaded=LOADED):
    decision = interpret.decide(loaded.scheme(None, WORKFLOW), found, journal, settings.SettingsLive(loaded, ""))[0]
    return (type(decision).__name__, getattr(decision, "name", None) or getattr(decision, "step", None) or getattr(decision, "reason", None))


def checkout(head=TARGET, members=SET):
    return e("checkout target", "ok", head, "engine", per={"members": members}, data={"head": head, "folder": "/w/epic-10"})


def walked(result, head=TARGET, members=SET, **extra):
    return e("qa", result, head, per={"members": members}, **extra)


def answered(question_of, answer, head=TARGET, members=SET):
    """The owner's answer at the ask `qa: <result>`: the step is the node it questions, the result its own."""
    return e("qa", question_of, head, "owner", answer=answer, per={"members": members})


def status(result="ok", members=SET):
    return e("epic status: done", result, None, "engine", per={"members": members})


def none_answer(answer, members=SET):
    return e("add tasks", "none", TARGET, "owner", answer=answer, per={"members": members})


def machine(text):
    return settings.load(None, machine_text=text, shipped=shipped.DIR)


# ---- an epic without QA

def test_epic_without_qa_closes_when_last_task_closes():
    plain = dict(body="no scenarios here")
    assert read(facts(open_=(12,), members="11:closed,12:open", **plain), []) == ("Wait", "members gate")
    assert read(facts(**plain), []) == ("Step", "epic status: done")
    assert read(facts(**plain), [status()]) == ("Step", "close task")
    assert read(facts(**plain), [status(), e("close task", "ok")])[0] == "End"
    assert read(facts(body=""), []) == ("Step", "epic status: done")


def test_an_epic_with_no_task_at_all_waits():
    assert read(facts(body="", members=""), []) == ("Wait", "members gate")


# ---- an epic with QA

def test_epic_with_qa_runs_on_target_head():
    assert read(facts(open_=(12,), members="11:closed,12:open"), []) == ("Wait", "members gate")
    assert read(facts(), []) == ("Step", "checkout target")
    assert read(facts(head=TARGET), [checkout()]) == ("Step", "qa")       # the checks node is off: the walk follows the checkout
    done = [checkout(), walked("pass")]
    assert read(facts(head=TARGET), done) == ("Step", "epic status: done")
    assert read(facts(head=TARGET), done + [status()]) == ("Step", "close task")
    assert read(facts(head=TARGET), done + [status(), e("close task", "ok")])[0] == "End"


def test_the_checks_node_is_off_until_an_edge_leads_to_it():
    on = machine('[workflows."epic close".nodes.checks]\ndisabled = false\n[workflows."epic close".edges."checkout target: checks"]\ndisabled = false\n'
                 '[workflows."epic close".edges."checks: not passed"]\ndisabled = false\n')
    assert read(facts(head=TARGET), [checkout()], on) == ("Step", "checks")
    assert read(facts(head=TARGET), [checkout(), e("checks", "passed", TARGET, per={"members": SET})], on) == ("Step", "qa")
    failed = [checkout(), e("checks", "failed", TARGET, per={"members": SET})]
    assert read(facts(head=TARGET), failed, on) == ("Step", "qa")        # a failed check is the walk's input, not a stop


def test_the_scheme_reads_the_epic_condition_from_a_setting():
    other = machine('[workflows."epic close".edges."qa gate: to qa"]\nwhen = "\'ui\' in labels"\n')
    assert read(facts(), [], other) == ("Step", "epic status: done")


# ---- a member added after the pass

def test_member_added_after_pass_returns_to_wait():
    done = [checkout(), walked("pass")]
    assert read(facts(head=TARGET), done) == ("Step", "epic status: done")
    assert read(facts(head=TARGET, open_=(14,), members=GREW), done) == ("Wait", "members gate")
    assert read(facts(head=MOVED, members=GREW_CLOSED), done) == ("Step", "checkout target")       # added and closed: the walk is for the new set, on the new head
    assert read(facts(head=MOVED, members=GREW_CLOSED), done + [checkout(MOVED, GREW_CLOSED)]) == ("Step", "qa")
    assert read(facts(head=MOVED, members=GREW_CLOSED), done + [checkout(MOVED, GREW_CLOSED), walked("pass", MOVED, GREW_CLOSED)]) == ("Step", "epic status: done")


def test_a_member_reopened_after_the_pass_returns_to_wait():
    done = [checkout(), walked("pass")]
    assert read(facts(head=TARGET, open_=(12,), members="11:closed,12:open"), done) == ("Wait", "members gate")


def test_a_set_that_did_not_change_is_not_walked_again():
    assert read(facts(head="t9"), [checkout(), walked("pass")]) == ("Step", "epic status: done")      # the target moved by other work: no new walk


# ---- fail

def test_fail_asks_then_creates_tasks_waits_closed_then_qa_again():
    failed = [checkout(), walked("fail", data=FINDINGS)]
    assert read(facts(head=TARGET), failed) == ("Ask", "qa: fail")
    create = failed + [answered("fail", "create tasks")]
    assert read(facts(head=TARGET), create) == ("Step", "add tasks")
    added = create + [e("add tasks", "ok", TARGET, per={}, data={"tasks": [101]})]
    assert read(facts(head=TARGET, open_=(101,), members="11:closed,12:closed,101:open"), added) == ("Wait", "members gate")
    closed = "11:closed,12:closed,101:closed"
    assert read(facts(head=MOVED, members=closed), added) == ("Step", "checkout target")
    rerun = added + [checkout(MOVED, closed)]
    assert read(facts(head=MOVED, members=closed), rerun) == ("Step", "qa")
    assert read(facts(head=MOVED, members=closed), rerun + [walked("pass", MOVED, closed)]) == ("Step", "epic status: done")


def test_the_edge_of_a_fail_is_the_setting_that_skips_the_question():
    direct = machine('[workflows."epic close".edges."qa: fail"]\nto = "add tasks"\n')
    assert read(facts(head=TARGET), [checkout(), walked("fail", data=FINDINGS)], direct) == ("Step", "add tasks")


def test_a_fail_with_no_findings_asks_before_it_closes_or_walks_again():
    journal = [checkout(), walked("fail"), answered("fail", "create tasks"), e("add tasks", "none", TARGET)]
    assert read(facts(head=TARGET), journal) == ("Ask", "add tasks: none")
    assert read(facts(head=TARGET), journal[:3] + [none_answer("retry qa")]) == ("Step", "qa")
    assert read(facts(head=TARGET), journal[:3] + [none_answer("close anyway")]) == ("Step", "epic status: done")
    assert read(facts(head=TARGET), journal[:3] + [none_answer("stop")])[0] == "End"


def test_a_partial_write_of_the_tasks_is_a_question_and_a_retry_writes_the_rest():
    created = "11:closed,12:closed,101:open"
    journal = [checkout(), walked("fail", data=FINDINGS), answered("fail", "create tasks"), e("add tasks", "partial", TARGET, data={"tasks": [101]})]
    assert read(facts(head=TARGET, open_=(101,), members=created), journal) == ("Ask", "add tasks")      # the set changed with the first task: the question stays
    assert read(facts(head=TARGET, open_=(101,), members=created), journal + [e("add tasks", "ok", TARGET)]) == ("Wait", "members gate")


# ---- close anyway

def test_close_anyway_binds_to_member_set():
    failed = [checkout(), walked("fail", data=FINDINGS)]
    anyway = failed + [answered("fail", "close anyway")]
    assert read(facts(head=TARGET), anyway) == ("Step", "epic status: done")
    assert read(facts(head=TARGET, open_=(14,), members=GREW), anyway) == ("Wait", "members gate")       # a changed set: the answer is not for it
    assert read(facts(head=MOVED, members=GREW_CLOSED), anyway) == ("Step", "checkout target")
    assert read(facts(head=TARGET), failed + [answered("fail", "stop")])[0] == "End"


def test_a_question_waits_whatever_the_set_does_and_its_answer_is_refused_when_the_set_changed():
    failed = [checkout(), walked("fail", data=FINDINGS)]
    assert read(facts(head=TARGET, open_=(14,), members=GREW), failed) == ("Ask", "qa: fail")
    assert "members" in LOADED.scheme(None, WORKFLOW).nodes["qa: fail"].per


# ---- limits and the engine's own results

def test_round_limit_asks_and_close_anyway_closes():
    rounds = [checkout()] + [walked("fail", data=FINDINGS)] * 3
    assert read(facts(head=TARGET), rounds) == ("Ask", "qa: round limit")
    assert read(facts(head=TARGET), rounds + [e("qa", "round limit", TARGET, "owner", answer="close anyway", per={"members": SET})]) == ("Step", "epic status: done")
    assert read(facts(head=TARGET), rounds + [e("qa", "round limit", TARGET, "owner", answer="one more round", per={"members": SET})]) == ("Step", "qa")
    assert read(facts(head=TARGET), rounds + [e("qa", "round limit", TARGET, "owner", answer="stop", per={"members": SET})])[0] == "End"


def test_no_scenario_asks():
    journal = [checkout(), walked("no scenario")]
    assert read(facts(head=TARGET), journal) == ("Ask", "qa: no scenario")
    assert read(facts(head=TARGET), journal + [answered("no scenario", "close anyway")]) == ("Step", "epic status: done")
    assert read(facts(head=TARGET), journal + [answered("no scenario", "one more round")]) == ("Step", "qa")


def test_invalid_verdict_walks_once_more_then_asks():
    first = [checkout(), walked("invalid verdict")]
    assert read(facts(head=TARGET), first) == ("Step", "qa again")
    assert read(facts(head=TARGET), first + [e("qa again", "invalid verdict", TARGET, per={"members": SET})]) == ("Ask", "qa: invalid verdict")
    assert read(facts(head=TARGET), first + [e("qa again", "pass", TARGET, per={"members": SET})]) == ("Step", "epic status: done")
    assert read(facts(head=TARGET), first + [e("qa again", "fail", TARGET, per={"members": SET})]) == ("Ask", "qa: fail")
    assert read(facts(head=TARGET), first + [e("qa again", "no scenario", TARGET, per={"members": SET})]) == ("Ask", "qa: no scenario")


# ---- what is shipped

def test_disabled_by_default():
    assert WORKFLOW not in LOADED.repository_value("demo", "workflows")
    assert WORKFLOW not in settings.load(None, machine_text='[repositories.demo]\nbase = "master"\n', shipped=shipped.DIR).repository_value("demo", "workflows")
    works_on = settings.load(None, machine_text="", shipped=shipped.DIR).workflow_value("demo", WORKFLOW, "works_on")
    assert works_on == "epic"
    assert LOADED.workflow_value("demo", WORKFLOW, "starts_from") == "epics"
    assert LOADED.workflow_value("demo", WORKFLOW, "needs_epic_branch", True) is False


def test_scheme_check_passes():
    scheme = LOADED.scheme(None, WORKFLOW)
    assert [p for p in scheme_check.check(scheme, LIVE) if p.level == "error"] == []
    assert scheme.nodes["qa"].per == ("members",) and scheme.nodes["checkout target"].per == ("members",)
    assert (scheme.nodes["qa"].max_visits, scheme.nodes["qa again"].max_visits) == (3, 1)
    assert LOADED.value("roles.qa.writes_code") is False


@pytest.mark.parametrize("workflow", ["epic", "epic local"])
def test_the_other_epic_workflows_keep_their_branch(workflow):
    assert LOADED.workflow_value("demo", workflow, "needs_epic_branch", True) is True
