"""The next step of a workflow, derived from facts and the journal alone (singlepane/engine/decide.py)."""
import copy
from dataclasses import replace

import pytest

from singlepane.engine import decide as decide_module
from singlepane.engine import ports, run, settings, vocabulary
from singlepane.engine.decide import Workflow, decide
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.ports import Facts, Task
from tests.engine.golden import oracle

WORKFLOW = Workflow.from_settings(oracle.settings(), "task", run.STEPS)
ROUND_LIMIT = {"one more round": "worker", "accept": "checks", "stop": "end"}


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def e(step, result, head=None, source="role", **extra):
    return {"step": step, "result": result, "head": head, "source": source, **extra}


EARLY = [e("take task", "ok"), e("branch", "ok"), e("merge base", "ok"), e("worker", "done", "h1"), e("push", "ok", "h1")]
REVIEWED = EARLY + [e("reviewer", "go", "h1")]
CHECKED = REVIEWED + [e("checks", "passed", "h1")]
PR = dict(pr=7)

CASES = {
    "fresh task": (facts(head=None), [], Step("take task")),
    "worker next after the actions": (facts(head=None), EARLY[:3], Step("worker")),
    "push next after the worker": (facts(head=None), EARLY[:4], Step("push")),
    "review next": (facts(), EARLY, Step("reviewer")),
    "review go then checks": (facts(), REVIEWED, Step("checks")),
    "checks running": (facts(checks="pending"), REVIEWED, Wait("checks: checks_pending")),
    "checks passed then open PR": (facts(), CHECKED, Step("open PR")),
    "pr exists skips open PR, waits for the owner": (facts(**PR), CHECKED, Wait("owner yes on merge")),
    "owner yes present": (facts(**PR), CHECKED + [e("owner yes on merge", "yes", "h1", "owner")], Step("merge")),
    "owner yes for an older head does not count": (
        facts(head="h2", **PR), CHECKED + [e("owner yes on merge", "yes", "h1", "owner")], Step("reviewer")),
    "review no_go goes back to the worker": (facts(), EARLY + [e("reviewer", "no_go", "h1")], Step("worker")),
    "worker again then review again": (
        facts(head="h2"), EARLY + [e("reviewer", "no_go", "h1"), e("worker", "done", "h2"), e("push", "ok", "h2")], Step("reviewer")),
    "new head after go: back to the review": (facts(head="h2"), CHECKED, Step("reviewer")),
    "go recorded by the owner counts": (
        facts(), EARLY + [e("reviewer", "go", "h1", "owner")], Step("checks")),
    "go for another head does not count": (
        facts(head="h2"), EARLY + [e("reviewer", "go", "h1", "owner")], Step("reviewer")),
    "checks failed goes back to the worker": (
        facts(), REVIEWED + [e("checks", "failed", "h1")], Step("worker")),
    "checks result of an old head": (facts(head="h2"), REVIEWED + [e("checks", "passed", "h1")], Step("reviewer")),
    "base conflict goes to the worker, who resolves it": (facts(conflict=True), CHECKED, Step("worker")),
    "round limit asks the owner": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1"), e("worker", "done", "h2"), e("reviewer", "no_go", "h2"),
                 e("worker", "done", "h3"), e("reviewer", "no_go", "h3")],
        Ask("reviewer: round limit", ROUND_LIMIT)),
    "owner: one more round": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="one more round")], Step("worker")),
    "owner: accept goes on to checks": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="accept")], Step("checks")),
    "owner: stop ends": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="stop")], End("stop")),
    "rounds restart after the owner's answer": (
        facts(head="h4"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="one more round"),
           e("worker", "done", "h4"), e("reviewer", "no_go", "h4")], Step("worker")),
    "a role that needs the owner asks": (
        facts(), EARLY + [e("reviewer", "escalate", "h1")], Ask("reviewer", {})),
    "owner declined the merge": (
        facts(**PR), CHECKED + [e("owner yes on merge", "no", "h1", "owner")], Step("worker")),
    "owner stopped the task at the merge question": (
        facts(**PR), CHECKED + [e("owner yes on merge", "stop", "h1", "owner")], End("owner yes on merge: stop")),
    "owner retried a failed worker": (
        facts(), EARLY + [e("worker", "failed", "h1"), e("worker", "retry", "h1", "owner", action="retry")], Step("worker")),
    "owner retried a role that went to the owner": (
        facts(), EARLY + [e("reviewer", "escalate", "h1"), e("reviewer", "retry", "h1", "owner", action="retry")], Step("reviewer")),
    "owner stopped a task": (
        facts(), EARLY + [e("reviewer", "escalate", "h1"), e("reviewer", "stop", "h1", "owner", action="stop")], End("stopped by the owner")),
    "owner stopped a base conflict": (
        facts(conflict=True), EARLY + [e("base conflict", "stop", "h1", "owner", action="stop")], End("stopped by the owner")),
    "all steps done": (
        facts(**PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1"), e("close task", "ok", "h1")], End("done")),
    "the task's status is set, then the task closed": (
        facts(**PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1")], Step("close task")),
    "closed by its PR's merge: the status is set": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")], Step("task status: done")),
    "closed by its PR's merge: the task is closed": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1")], Step("close task")),
    "closed by its PR's merge: all steps done": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1"), e("close task", "ok", "h1")], End("done")),
    "task closed": (facts(closed=True), [], End("task closed")),
    "task closed beats a pending step": (facts(closed=True), EARLY, End("task closed")),
}


@pytest.mark.parametrize("name", CASES)
def test_the_next_step(name):
    given, journal, expected = CASES[name]
    assert decide(WORKFLOW, given, journal) == expected


@pytest.mark.parametrize("name", CASES)
def test_the_same_journal_replayed_gives_the_same_answer(name):
    given, journal, _ = CASES[name]
    before = copy.deepcopy(journal)
    first = decide(WORKFLOW, given, journal)
    assert decide(WORKFLOW, given, journal) == first
    assert journal == before


def test_per_head_comes_from_settings_and_defaults_to_review_checks_owner_yes():
    assert WORKFLOW.per["head"] == ("reviewer", "checks", "owner yes on merge")
    assert WORKFLOW.per["commit"] == ("push",)
    assert oracle.settings().value("workflows.task.per.head") == [
        "reviewer", "checks", "owner yes on merge"]


def test_a_workflow_whose_per_head_is_only_the_checks_keeps_the_review_on_a_new_head():
    workflow = replace(WORKFLOW, per={"head": ("checks",)})
    assert decide(workflow, facts(head="h2"), CHECKED) == Step("checks")


def test_the_round_limit_comes_from_the_role_settings():
    workflow = replace(WORKFLOW, rounds={**WORKFLOW.rounds, "reviewer": 1})
    journal = EARLY + [e("reviewer", "no_go", "h1")]
    assert decide(workflow, facts(), journal) == Ask("reviewer: round limit", ROUND_LIMIT)


def test_which_results_pass_comes_from_settings():
    assert WORKFLOW.passes["reviewer"] == frozenset({"go"})
    assert WORKFLOW.passes["checks"] == frozenset({"passed"})
    strict = replace(WORKFLOW, passes={**WORKFLOW.passes, "reviewer": frozenset({"approved"})})
    assert decide(strict, facts(), EARLY + [e("reviewer", "go", "h1")]) == Ask("reviewer", {})
    assert decide(strict, facts(), EARLY + [e("reviewer", "approved", "h1")]) == Step("checks")


BASE_MOVED = {
    "base moved before the review: merged first": (facts(base_ahead=1), EARLY, Step("merge base")),
    "base moved after the checks: merged again": (facts(base_ahead=2), CHECKED, Step("merge base")),
    "base moved while the PR waits for the owner": (facts(base_ahead=1, **PR), CHECKED, Step("merge base")),
    "base not moved: the owner is waited for": (facts(base_ahead=0, **PR), CHECKED, Wait("owner yes on merge")),
    "base moved after the merge: nothing is merged into a merged branch": (
        facts(base_ahead=1, **PR), CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")],
        Step("task status: done")),
}


@pytest.mark.parametrize("name", BASE_MOVED)
def test_a_base_that_moved_is_merged_in_again_until_the_task_is_merged(name):
    found, journal, expected = BASE_MOVED[name]
    assert decide(WORKFLOW, found, journal) == expected


ASKED = {
    "a result that passes nothing and routes nowhere": EARLY + [e("worker", "ask_owner", "h1")],
    "a round limit": EARLY + [e("reviewer", "no_go", "h1")] * 3,
    "a forbidden word": EARLY + [{"aborted": "open PR", "reason": "word", "source": "engine"},
                                 {"asked": "open PR: forbidden word", "options": {}, "head": "h1", "source": "guard"}],
    "a gave up": EARLY + [{"asked": "merge: gave up", "options": {}, "head": "h1", "source": "daemon"}],
}
ASKS = {
    "a result that passes nothing and routes nowhere": Ask("worker", {}),
    "a round limit": Ask("reviewer: round limit", ROUND_LIMIT),
    "a forbidden word": Ask("open PR: forbidden word", {}),
    "a gave up": Ask("merge: gave up", {}),
}


@pytest.mark.parametrize("name", ASKED)
@pytest.mark.parametrize("moved", [dict(base_ahead=3), dict(conflict=True), dict(base_ahead=3, conflict=True), dict(head="h9")])
def test_an_open_question_stops_the_task_whatever_the_base_does(name, moved):
    assert decide(WORKFLOW, facts(**moved), ASKED[name]) == ASKS[name]


@pytest.mark.parametrize("moved", [dict(head="h9"), dict(head="h9", base_ahead=3), dict(head="h9", conflict=True)])
def test_a_question_from_a_per_head_step_stays_open_when_the_head_changes(moved):
    journal = EARLY + [e("reviewer", "escalate", "h1")]
    assert decide(WORKFLOW, facts(**moved), journal) == Ask("reviewer", {})


def test_after_the_owners_retry_the_base_still_ahead_is_merged():
    journal = EARLY + [e("worker", "ask_owner", "h1"), e("worker", "retry", "h1", "owner", action="retry")]
    assert decide(WORKFLOW, facts(base_ahead=3), journal) == Step("merge base")
    assert decide(WORKFLOW, facts(base_ahead=3), journal[:-1]) == Ask("worker", {})


def test_after_the_owners_retry_of_a_forbidden_word_the_base_still_ahead_is_merged():
    journal = ASKED["a forbidden word"] + [e("open PR", "retry", "h1", "owner", action="retry")]
    assert decide(WORKFLOW, facts(base_ahead=3), journal) == Step("merge base")


def test_a_step_with_no_passing_result_in_settings_never_passes():
    bare = replace(WORKFLOW, passes={})
    assert decide(bare, facts(head=None), [e("take task", "ok")]) == Ask("take task", {})


def test_without_a_round_limit_route_in_settings_the_owner_is_asked_with_no_options():
    on = {key: value for key, value in WORKFLOW.on.items() if key != "reviewer: round limit"}
    workflow = replace(WORKFLOW, on=on, rounds={**WORKFLOW.rounds, "reviewer": 1})
    assert decide(workflow, facts(), EARLY + [e("reviewer", "no_go", "h1")]) == Ask("reviewer: round limit", {})


MERGES = [e("merge base", "ok")] * 3
RESOLVES = [e("worker", "done", "h1")] * 3
WORKER_LIMIT = {"one more round": "worker", "stop": "end"}


def test_a_conflict_is_resolved_by_the_worker_and_has_a_limit_from_settings():
    assert WORKFLOW.on["base conflict"] == "worker" and WORKFLOW.rounds["worker"] == 3
    journal = EARLY[:3] + RESOLVES
    assert decide(WORKFLOW, facts(conflict=True), journal[:5]) == Step("worker")
    assert decide(WORKFLOW, facts(conflict=True), journal) == Ask("worker: round limit", WORKER_LIMIT)


def test_no_conflict_no_limit():
    assert decide(WORKFLOW, facts(), EARLY[:1] + MERGES) == Step("branch")
    assert decide(WORKFLOW, facts(head="h1"), EARLY[:3] + RESOLVES) == Step("push")


def test_the_owner_answers_the_worker_limit_of_a_conflict():
    journal = EARLY[:3] + RESOLVES
    stop = journal + [e("worker", "round limit", None, "owner", answer="stop")]
    retry = journal + [e("worker", "round limit", None, "owner", answer="one more round")]
    assert decide(WORKFLOW, facts(conflict=True), stop) == End("stop")
    assert decide(WORKFLOW, facts(conflict=True), retry) == Step("worker")


def test_the_conflict_route_and_per_head_are_settings_not_code():
    bare = Workflow(name="w", steps=WORKFLOW.steps)
    assert bare.per == {} and bare.on == {}
    no_route = replace(WORKFLOW, on={k: v for k, v in WORKFLOW.on.items() if k != "base conflict"})
    assert decide(no_route, facts(conflict=True), CHECKED) == Ask("base conflict", {})
    elsewhere = replace(WORKFLOW, on={**WORKFLOW.on, "base conflict": "worker"})
    assert decide(elsewhere, facts(conflict=True), CHECKED) == Step("worker")


def test_there_is_one_facts_and_it_is_the_one_of_ports():
    assert decide_module.Facts is ports.Facts
    assert ports.Facts(task=Task(1, "t", "open", None), head=None, base="m", pr=None, checks="none",
                       closed=False).conflict is False


def route_of(workflow, route):
    return replace(workflow, on={**WORKFLOW.on, "base conflict": route})


def test_a_conflict_with_no_route_in_settings_asks_the_owner():
    no_route = replace(WORKFLOW, on={k: v for k, v in WORKFLOW.on.items() if k != "base conflict"})
    assert decide(no_route, facts(conflict=True), CHECKED) == Ask("base conflict", {})


def test_a_conflict_route_to_end_ends():
    assert decide(route_of(WORKFLOW, "end"), facts(conflict=True), CHECKED) == End("base conflict")


ON_CONFLICT = {"ask": {"merge it": "merge base", "give up": "end"}}


def test_a_conflict_route_that_asks_asks_with_its_options():
    workflow = route_of(WORKFLOW, ON_CONFLICT)
    assert decide(workflow, facts(conflict=True), CHECKED) == Ask("base conflict", ON_CONFLICT["ask"])


def test_the_owners_answer_to_a_conflict_question_is_followed():
    workflow = route_of(WORKFLOW, ON_CONFLICT)
    merge = CHECKED + [e("base conflict", "ask", None, "owner", answer="merge it")]
    assert decide(workflow, facts(conflict=True), merge) == Step("merge base")
    assert decide(workflow, facts(conflict=True), merge + [e("merge base", "ok")]) == Ask("base conflict", ON_CONFLICT["ask"])
    stop = CHECKED + [e("base conflict", "ask", None, "owner", answer="give up")]
    assert decide(workflow, facts(conflict=True), stop) == End("give up")


def test_a_round_limit_route_that_is_a_step_or_end_is_followed_not_asked():
    journal = EARLY + [e("reviewer", "no_go", "h1")]
    limited = replace(WORKFLOW, rounds={**WORKFLOW.rounds, "reviewer": 1})
    to_step = replace(limited, on={**WORKFLOW.on, "reviewer: round limit": "worker"})
    to_end = replace(limited, on={**WORKFLOW.on, "reviewer: round limit": "end"})
    assert decide(to_step, facts(), journal) == Step("worker")
    assert decide(to_end, facts(), journal) == End("reviewer: round limit")


def test_the_worker_limit_route_that_is_end_ends():
    workflow = replace(WORKFLOW, on={**WORKFLOW.on, "worker: round limit": "end"})
    assert decide(workflow, facts(conflict=True), EARLY[:3] + RESOLVES) == End("worker: round limit")


def test_a_merge_base_limit_route_that_is_a_step_is_followed_not_asked():
    workflow = replace(WORKFLOW, on={**WORKFLOW.on, "base conflict": "merge base", "merge base: round limit": "worker"},
                       rounds={**WORKFLOW.rounds, "merge base": 3})
    assert decide(workflow, facts(conflict=True), EARLY[:1] + MERGES) == Step("worker")


# ---- the step registry: decide names no step

NAMES = ("owner yes on merge", "open PR", "checks", "merge base", "merge", "retarget", "split task", "base conflict",
         "round limit", "retry", "stop")


@pytest.mark.parametrize("module", [decide_module, settings])
def test_decide_and_settings_hold_no_step_event_or_action_name(module):
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(module))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    found = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
             and id(node) not in docstrings}
    assert found.isdisjoint(NAMES), sorted(found & set(NAMES))


def test_the_vocabulary_holds_the_engines_own_words():
    assert {"retarget", "split task", "cleanup"} <= {n for n, s in vocabulary.ENGINE_OWN.items() if s.engine_own}
    assert vocabulary.EVENTS == {"base conflict": "conflict", "round limit": None}
    assert vocabulary.OWNER_ACTIONS == ("retry", "stop")


RENAMED = {"open PR": "open request", "owner yes on merge": "approve", "checks": "ci", "merge base": "sync", "merge": "ship"}


def renamed(text):
    if not isinstance(text, str):
        return text
    for old, new in RENAMED.items():
        if text == old or text.startswith(old + ":"):
            return new + text[len(old):]
    return text


def rename_route(route):
    return {"ask": {k: renamed(v) for k, v in route["ask"].items()}} if isinstance(route, dict) else renamed(route)


def renamed_workflow():
    specs = {**{renamed(n): s for n, s in run.STEPS.items() if n in RENAMED},
             **{n: s for n, s in run.STEPS.items() if n not in RENAMED}}
    specs["open request"] = run.StepSpec("codehost", skip_if="pr")
    specs["approve"] = run.StepSpec("ask", auto_yes="merge_without_owner")
    specs["ci"] = run.StepSpec("codehost", wait_while="checks_pending")
    specs["sync"] = run.StepSpec("git", redo_while="base_ahead", until_delivered=True)
    specs["ship"] = run.StepSpec("codehost", delivers=True, final=True)
    return replace(WORKFLOW, steps=tuple(renamed(s) for s in WORKFLOW.steps), per={k: tuple(renamed(s) for s in v) for k, v in WORKFLOW.per.items()},
                   on={renamed(k): rename_route(v) for k, v in WORKFLOW.on.items()},
                   rounds={renamed(k): v for k, v in WORKFLOW.rounds.items()},
                   passes={renamed(k): v for k, v in WORKFLOW.passes.items()}, specs=specs)


def rename_decision(decision):
    if isinstance(decision, Ask):
        return Ask(renamed(decision.step), {k: renamed(v) for k, v in decision.options.items()})
    if isinstance(decision, (Step, Wait)):
        return type(decision)(renamed(decision.name if isinstance(decision, Step) else decision.step))
    return decision


@pytest.mark.parametrize("name", CASES)
def test_a_workflow_with_renamed_steps_decides_as_the_shipped_one(name):
    given, journal, expected = CASES[name]
    renamed_journal = [{**entry, "step": renamed(entry["step"])} if "step" in entry else entry for entry in journal]
    expected = rename_decision(expected)
    if isinstance(expected, End):
        expected = End(renamed(expected.reason))
    assert decide(renamed_workflow(), given, renamed_journal) == expected


def test_a_final_step_named_ship_keeps_a_closed_tasks_later_steps_running():
    flow = Workflow("w", ("ship", "after"), passes={"ship": frozenset({"ok"}), "after": frozenset({"ok"})},
                    specs={"ship": run.StepSpec("codehost", final=True), "after": run.StepSpec("tracker")})
    assert decide(flow, facts(closed=True), [e("ship", "ok")]) == Step("after")
    assert decide(flow, facts(closed=True), []) == End("task closed")
    plain = replace(flow, specs={"ship": run.StepSpec("codehost"), "after": run.StepSpec("tracker")})
    assert decide(plain, facts(closed=True), [e("ship", "ok")]) == End("task closed")


def test_checks_pending_is_a_property_of_the_facts():
    assert facts(checks="pending").checks_pending and not facts(checks="passed").checks_pending


# ---- C6: per facts, rounds, starts_when, waits

def per_flow(**kw):
    base = dict(steps=("a", "b"), passes={"a": frozenset({"ok"}), "b": frozenset({"ok"})},
                specs={"a": run.StepSpec("tracker"), "b": run.StepSpec("tracker")})
    return Workflow("w", **{**base, **kw})


def needing(*triples):
    return tuple(triples)


def test_a_changed_threads_digest_sends_the_workflow_back_to_the_first_step_listed_under_it():
    flow = per_flow(per={"threads": ("a", "b")})
    work = needing(("t1", "c1", "u1"))
    digest = decide_module.work_digest(work)
    journal = [e("a", "ok", per={"threads": "d1"})]
    assert decide(flow, facts(needs_work=work), journal) == Step("a")
    same = [e("a", "ok", per={"threads": digest})]
    assert decide(flow, facts(needs_work=work), same) == Step("b")


def test_a_round_whose_last_step_is_done_ends_whatever_the_per_facts_say():
    flow = per_flow(per={"threads": ("a", "b")})
    work = needing(("t1", "c1", "u1"))
    journal = [e("a", "ok", per={"threads": ""}), e("b", "ok", per={"threads": ""})]
    assert decide(flow, facts(needs_work=work), journal) == End("done")


def test_work_the_snapshot_has_seen_is_not_new_and_work_it_has_not_is():
    work = (("t1", "c1", "u1"), ("t2", "c2", "u2"))
    journal = [{"started": "a", "snapshot": {"t1": {"c1": "u1"}}}]
    assert decide_module.new_work(work, journal) == (("t2", "c2", "u2"),)
    assert decide_module.new_work(work, []) == work
    assert decide_module.work_digest(()) == ""
    assert decide_module.work_digest(work) == decide_module.work_digest(tuple(reversed(work))) != ""
    assert len(decide_module.work_digest(work)) == 16


def test_a_commit_that_moved_sends_the_workflow_back_to_the_first_step_under_per_commit():
    flow = per_flow(steps=("a", "b", "c"), passes={s: frozenset({"ok"}) for s in "abc"},
                    specs={s: run.StepSpec("tracker") for s in "abc"}, per={"commit": ("b",)})
    journal = [e("a", "ok"), e("b", "ok", per={"commit": "c1"})]
    assert decide(flow, facts(commit="c1"), journal) == Step("c")
    assert decide(flow, facts(commit="c2"), journal) == Step("b")


ROUND = dict(again_on="head", per={"head": ("a",)})


def test_a_new_round_starts_when_the_head_it_worked_on_is_not_the_head_now():
    flow = per_flow(**ROUND)
    first = [e("a", "ok", "h1"), e("b", "ok", "h1"), {"ended": "done", "again": "h1"}]
    assert decide(flow, facts(head="h1"), first) == End("done")
    assert decide(flow, facts(head="h2"), first) == Step("a")
    second = first + [e("a", "ok", "h2")]
    assert decide(flow, facts(head="h2"), second) == Step("b")       # only the entries after `ended` are replayed
    assert decide(flow, facts(head="h2"), first + [e("a", "ok", "h2"), e("b", "ok", "h2")]) == End("done")


def test_a_workflow_that_does_not_start_while_its_fact_is_false_has_no_first_round():
    flow = per_flow(starts_when="pr")
    assert decide(flow, facts(pr=None), []) == End("nothing to do")
    assert decide(flow, facts(pr=7), []) == Step("a")
    assert decide(flow, facts(pr=None), [e("a", "ok")]) == Step("b")       # a round in progress is not gated


def test_starts_when_gates_the_round_after_an_ended_too():
    flow = per_flow(starts_when="pr", **ROUND)
    ended = [e("a", "ok", "h1"), e("b", "ok", "h1"), {"ended": "done", "again": "h1"}]
    assert decide(flow, facts(head="h2", pr=None), ended) == End("done")
    assert decide(flow, facts(head="h2", pr=7), ended) == Step("a")


def test_cleanup_entries_after_an_ended_are_no_round():
    flow = per_flow(**ROUND)
    ended = [e("a", "ok", "h1"), e("b", "ok", "h1"), {"ended": "done", "again": "h1"},
             {"started": "cleanup"}, e("cleanup", "ok", "h1")]
    assert decide(flow, facts(head="h1"), ended) == End("done")
    assert decide(flow, facts(head="h2"), ended) == Step("a")


def test_a_step_waits_while_its_fact_holds():
    flow = per_flow(waits={"b": "conflict"}, on={"base conflict": "a"})
    assert decide(flow, facts(conflict=True), [e("a", "ok")]) == Wait("b: conflict")
    assert decide(flow, facts(conflict=False), [e("a", "ok")]) == Step("b")


def test_merge_waits_for_unanswered_threads_in_the_shipped_task_workflow():
    flow = replace(WORKFLOW, waits={"merge": "needs_work"})
    given = facts(needs_work=(("t", "c", "u"),), **PR)
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner")]
    assert decide(flow, given, journal) == Wait("merge: needs_work")
    assert decide(flow, facts(**PR), journal) == Step("merge")


def test_push_failures_route_back_to_the_worker_in_the_shipped_workflow():
    assert WORKFLOW.on["push: moved"] == "worker" and WORKFLOW.on["push: changed"] == "worker"
    assert decide(WORKFLOW, facts(), EARLY[:4] + [e("push", "moved", "h1")]) == Step("worker")
    assert decide(WORKFLOW, facts(), EARLY[:4] + [e("push", "changed", "h1")]) == Step("worker")


ABORT = {"aborted": "merge base", "reason": "the base conflicts", "source": "engine"}
BEGIN = {"started": "worker", "handle": "w", "source": "engine"}
CONFLICT_RUN = [ABORT, BEGIN, e("worker", "done", "h1")]
CONFLICT_LIMIT = {"one more round": "worker", "stop": "end"}


def test_base_conflicts_do_not_use_up_the_rounds_of_the_worker():
    journal = EARLY + [e("reviewer", "no_go", "h1")] + CONFLICT_RUN * 3
    assert decide(WORKFLOW, facts(conflict=True), journal) == Step("worker")


def test_the_conflicts_in_a_row_have_a_limit_of_their_own_from_settings():
    assert WORKFLOW.conflict_rounds == 5 and WORKFLOW.on["base conflict: round limit"]["ask"] == CONFLICT_LIMIT
    workflow = replace(WORKFLOW, conflict_rounds=2)
    assert decide(workflow, facts(conflict=True), EARLY + CONFLICT_RUN * 1) == Step("worker")
    assert decide(workflow, facts(conflict=True), EARLY + CONFLICT_RUN * 2) == Ask("base conflict: round limit", CONFLICT_LIMIT)


def test_three_no_go_rounds_still_ask_the_worker_limit():
    journal = EARLY + [e("checks", "failed", "h1"), e("worker", "done", "h1")] * 3
    assert decide(WORKFLOW, facts(conflict=True), journal) == Ask("worker: round limit", WORKER_LIMIT)


def test_a_clean_merge_restarts_the_conflict_count():
    workflow = replace(WORKFLOW, conflict_rounds=2)
    journal = EARLY[:2] + CONFLICT_RUN + [e("merge base", "ok")] + [e("merge base", "ok")] + CONFLICT_RUN
    assert decide(workflow, facts(conflict=True), journal) == Step("worker")
    assert decide(workflow, facts(conflict=True), EARLY[:2] + CONFLICT_RUN + [e("merge base", "ok")] + CONFLICT_RUN) \
        == Ask("base conflict: round limit", CONFLICT_LIMIT)


def test_the_owner_answers_the_conflict_limit():
    workflow = replace(WORKFLOW, conflict_rounds=2)
    journal = EARLY + CONFLICT_RUN * 2
    stop = journal + [e("base conflict", "round limit", None, "owner", answer="stop")]
    retry = journal + [e("base conflict", "round limit", None, "owner", answer="one more round")]
    assert decide(workflow, facts(conflict=True), stop) == End("stop")
    assert decide(workflow, facts(conflict=True), retry) == Step("worker")
    assert decide(workflow, facts(conflict=True), retry + CONFLICT_RUN) == Step("worker")


ABORTED_LIMIT = EARLY[:3] + RESOLVES + [e("worker", "done", "h1"), {"aborted": "merge base"}]


@pytest.mark.parametrize("answer, expected", [("one more round", Step("worker")), ("stop", End("stop"))])
def test_the_owners_answer_to_a_round_limit_after_an_aborted_base_merge_is_no_conflict_run(answer, expected):
    assert decide(WORKFLOW, facts(conflict=True), ABORTED_LIMIT) == Ask("worker: round limit", WORKER_LIMIT)
    journal = ABORTED_LIMIT + [e("worker", "round limit", None, "owner", answer=answer)]
    assert decide(WORKFLOW, facts(conflict=True), journal) == expected


@pytest.mark.parametrize("name", CASES)
def test_decide_ignores_waiting(name):
    given, journal, expected = CASES[name]
    noted = [x for entry in journal for x in (entry, {"waiting": "worker", "reason": "no model is open: x", "source": "engine"})]
    assert decide(WORKFLOW, given, noted) == expected


# ---- the step `setup`: a command run in the new worktree, before every role

def _with_setup(flow):
    """The frozen `task` workflow has no step `setup`: add it after `branch`, as the shipped table lists it."""
    steps = list(flow.steps)
    steps.insert(steps.index("branch") + 1, "setup")
    return replace(flow, steps=tuple(steps), per={"setup": ("setup",), **flow.per}, passes={**flow.passes, "setup": frozenset({"ok"})},
                   specs={**flow.specs, "setup": run.STEPS["setup"]})


SETUP_FLOW = _with_setup(Workflow.from_settings(oracle.settings(), "task", run.STEPS))
MARK = "a" * 64
BRANCHED = [e("take task", "ok"), e("branch", "ok")]
SET_UP = BRANCHED + [e("setup", "ok", "h1", "engine", per={"setup": MARK})]


def with_setup(**kw):
    return facts(**{"no_setup": False, "setup_mark": MARK, **kw})


def test_setup_skipped_when_empty():
    assert decide(SETUP_FLOW, facts(head=None), BRANCHED) == Step("merge base")
    assert decide(SETUP_FLOW, facts(head=None, no_setup=False), BRANCHED) == Step("setup")


def test_setup_marker():
    assert ports.Facts.__dataclass_fields__["setup_mark"].default == ""
    assert decide_module.PER["setup"](facts(setup_mark=MARK), []) == MARK
    assert decide_module.PER["setup"].answers_stale is False
    assert all(decide_module.PER[fact].answers_stale for fact in ("head", "commit", "threads"))


def test_setup_replay_through_decide():
    assert decide(SETUP_FLOW, with_setup(head=None), SET_UP) == Step("merge base")
    assert decide(SETUP_FLOW, with_setup(head=None, setup_mark=""), SET_UP) == Step("setup")      # the marker is gone: a recreated worktree
    assert decide(SETUP_FLOW, with_setup(head=None, setup_mark="b" * 64), SET_UP) == Step("setup")  # the command changed
    later = SET_UP + [e("merge base", "ok"), e("worker", "done", "h1")]
    assert decide(SETUP_FLOW, with_setup(head=None, setup_mark=""), later) == Step("setup")       # before the next role, whatever ran


def test_setup_stale_while_question_open():
    asked = {"asked": "worker: split", "options": {}, "head": "h1", "commit": None, "per": {"setup": MARK}, "source": "role"}
    entries = SET_UP + [e("merge base", "ok"), e("worker", "split", "h1", data={"tasks": ["a"]})]
    flow = replace(SETUP_FLOW, on={**SETUP_FLOW.on, "worker: split": {"ask": {"yes": "split task", "no": "worker"}}})
    assert isinstance(decide(flow, with_setup(head=None, setup_mark=""), entries), Ask)           # the open question is not taken back
    answered = entries + [e("worker", "split", "h1", "owner", answer="no")]
    assert decide(flow, with_setup(head=None, setup_mark=""), answered) == Step("setup")          # the first step after the answer: setup, then the worker


def test_setup_failed_is_tried_again_by_the_step_not_asked():
    entries = BRANCHED + [e("setup", "failed", "h1", "engine", data={"tail": "x"})]
    assert decide(SETUP_FLOW, facts(head=None, no_setup=False), entries) == Step("setup")


def test_before_conflict_by_property():
    prepare = lambda before: vocabulary.StepSpec("git", before_conflict=before)
    def flow(before):
        return Workflow("t", ("prepare", "worker"), {"base conflict": "worker"}, {}, passes={"prepare": frozenset({"ok"}), "worker": frozenset({"done"})},
                        specs={"prepare": prepare(before)}, registry={"prepare": prepare(before)}, roles=frozenset({"worker"}))
    assert decide(flow(True), facts(conflict=True), []) == Step("prepare")        # the order stays: prepare first, then the conflict route
    assert decide(flow(False), facts(conflict=True), []) == Step("worker")        # today's conflict route first
    assert decide(flow(True), facts(conflict=True), [e("prepare", "ok", "h1")]) == Step("worker")
