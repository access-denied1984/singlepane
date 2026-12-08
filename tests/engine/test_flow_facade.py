"""The `Flow` facade (singlepane/engine/flow.py): the old `Workflow` answers every question the run and the inbox asked of its fields."""
import pytest

from singlepane.engine import decide as decide_module
from singlepane.engine import flow as flow_module
from singlepane.engine import run
from singlepane.engine.decide import Workflow
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.ports import Facts, Task
from tests.engine.golden import oracle


def build(name):
    return Workflow.from_settings(oracle.settings(), name, run.STEPS)


TASK, COMMENTS, EPIC = build("task"), build("pr comments"), build("epic")


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def test_the_workflow_is_a_flow():
    assert isinstance(TASK, flow_module.Flow)
    assert (TASK.name, COMMENTS.name, EPIC.name) == ("task", "pr comments", "epic")


def test_decisions_equal_decide():
    journal = [{"step": "take task", "result": "ok", "head": None, "source": "engine"}]
    for flow in (TASK, COMMENTS, EPIC):
        assert flow.decisions(facts(head=None), journal) == [decide_module.decide(flow, facts(head=None), journal)]
    assert TASK.decisions(facts(head=None), []) == [Step("take task")]


def test_round_of_is_the_current_round():
    journal = [{"step": "take task", "result": "ok"}, {"ended": "done", "again": None}]
    assert COMMENTS.round_of(facts(), journal) == decide_module.current_round(COMMENTS, facts(), journal)
    assert TASK.round_of(facts(), []) == ([], None)


@pytest.mark.parametrize("flow, node, kind", [
    (TASK, "push", "git"), (TASK, "merge", "codehost"), (TASK, "owner yes on merge", "ask"), (TASK, "take task", "tracker"),
    (TASK, "worker", "role"), (COMMENTS, "fixer", "role"), (EPIC, "epic branch", STEPS_KIND := run.STEPS["epic branch"].kind),
    (TASK, "cleanup", "git"), (TASK, "no such node", None)])
def test_node_kind(flow, node, kind):
    assert flow.node_kind(node) == kind


def test_a_role_node_names_its_role():
    assert TASK.role_of_node("worker") == "worker"
    assert TASK.role_of_node("push") == ""


def test_per_facts_and_per_of():
    assert TASK.per_facts() == ("head", "commit")
    assert COMMENTS.per_facts() == ("commit", "threads")
    assert TASK.per_of("push") == ("commit",)
    assert TASK.per_of("reviewer") == ("head",)
    assert COMMENTS.per_of("reviewer") == ("commit", "threads")
    assert TASK.per_of("worker") == ()


def test_per_first_is_the_first_step_listed_under_a_fact():
    assert COMMENTS.per_first("threads") == "fixer"
    assert COMMENTS.per_first("head") == ""


def test_approver_of_is_the_ask_when_the_workflow_lists_it():
    assert TASK.approver_of("push") == ""
    assert COMMENTS.approver_of("push") == "owner yes on push"
    assert COMMENTS.approver_of("reply in threads") == "owner yes on reply"
    assert TASK.approver_of("worker") == ""


def test_approves_consumes_and_auto_yes_read_the_registry():
    assert TASK.approves("owner yes on merge") == "head"
    assert Workflow("w", ("owner yes on push target",), specs={"owner yes on push target": run.STEPS["owner yes on push target"]}).approves(
        "owner yes on push target") == "target"
    assert COMMENTS.consumes("reply in threads") == "replies"
    assert TASK.consumes("push") == ""
    assert TASK.auto_yes("owner yes on merge") == "merge_without_owner"
    assert TASK.auto_yes("worker") == ""


def test_tags_come_from_the_old_table():
    assert TASK.tags("worker") == frozenset({"pr_summary"})
    assert TASK.tags("owner yes on merge") == frozenset()


def test_own_options_are_the_recorded_options_else_passes_and_routes():
    assert TASK.own_options("worker", {"asked": "worker", "options": {"a": "worker", "b": "end"}}) == ["a", "b"]
    assert COMMENTS.own_options("owner yes on push", {"asked": "owner yes on push"}) == ["yes", "no"]
    assert COMMENTS.own_options("reviewer", {"asked": "reviewer"}) == sorted(COMMENTS.passes["reviewer"]) + ["no_go"]


def test_retryable_is_a_listed_node_and_repinnable_is_false():
    assert TASK.retryable("worker") and not TASK.retryable("fixer")
    assert TASK.repinnable() is False


def test_reads_names_a_fact_of_a_wait_or_a_wait_while_of_a_listed_step():
    assert TASK.reads("needs_work") and TASK.reads("earlier_members_pending")
    assert TASK.reads("checks_pending")
    assert not TASK.reads("members_not_ready") and EPIC.reads("members_not_ready")
    assert not COMMENTS.reads("needs_work") and not COMMENTS.reads("checkout_busy")
    assert not TASK.reads("checkout_busy")


def test_wakes_needs_host_again_when_on_end():
    assert TASK.wakes(facts()) == ()
    assert TASK.needs_host() == ("checks", "open_pr", "merge", "threads")
    assert COMMENTS.needs_host() == ("checks", "reply")
    assert COMMENTS.again_when() == "threads" and TASK.again_when() == ""
    assert TASK.on_end() == "cleanup"
    assert TASK.active_tokens(facts(), []) == [""]


def test_waiting_and_waits_on_fact():
    assert TASK.waiting(Wait("merge: needs_work")) and not TASK.waiting(Wait("checks: checks_pending")) and not TASK.waiting(Step("merge"))
    assert TASK.waits_on_fact(Wait("checks: checks_pending")) and not TASK.waits_on_fact(Wait("merge: needs_work"))
    assert not TASK.waits_on_fact(Ask("owner yes on merge", {})) and not TASK.waits_on_fact(End("done"))


def test_replies_is_a_listed_action_that_posts_per_thread():
    assert COMMENTS.replies() and not TASK.replies()
