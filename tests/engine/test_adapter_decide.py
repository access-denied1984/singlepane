"""Tests of the old `Workflow` adapter and its decider that the `task` scheme tests do not copy (kept from the retired old decider test module)."""
from dataclasses import replace

from singlepane.engine import decide as decide_module
from singlepane.engine import ports, run, vocabulary
from singlepane.engine.decide import Workflow, decide
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.ports import Facts, Task
from tests.engine.golden import oracle

WORKFLOW = Workflow.from_settings(oracle.settings(), "task", run.STEPS)


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def e(step, result, head=None, source="role", **extra):
    return {"step": step, "result": result, "head": head, "source": source, **extra}


EARLY = [e("take task", "ok"), e("branch", "ok"), e("merge base", "ok"), e("worker", "done", "h1"), e("push", "ok", "h1")]
REVIEWED = EARLY + [e("reviewer", "go", "h1")]
CHECKED = REVIEWED + [e("checks", "passed", "h1")]
PR = dict(pr=7)

def test_there_is_one_facts_and_it_is_the_one_of_ports():
    assert decide_module.Facts is ports.Facts
    assert ports.Facts(task=Task(1, "t", "open", None), head=None, base="m", pr=None, checks="none",
                       closed=False).conflict is False



def test_a_conflict_with_no_route_in_settings_asks_the_owner():
    no_route = replace(WORKFLOW, on={k: v for k, v in WORKFLOW.on.items() if k != "base conflict"})
    assert decide(no_route, facts(conflict=True), CHECKED) == Ask("base conflict", {})


def test_the_vocabulary_holds_the_engines_own_words():
    assert {"retarget", "split task", "cleanup"} <= {n for n, s in vocabulary.ENGINE_OWN.items() if s.engine_own}
    assert vocabulary.EVENTS == {"base conflict": "conflict", "round limit": None}
    assert vocabulary.OWNER_ACTIONS == ("retry", "stop")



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
