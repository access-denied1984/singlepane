"""The staged scheme `task` decides what the old engine's tests of the shipped `task` workflow asserted (tests ported from the retired old-decider test module).

Compared as (kind, node, option names, end reason): a scheme ask carries no targets, and a wait is named by its gate node."""
import copy
import tomllib

import pytest

from singlepane.engine import interpret, scheme
from singlepane.engine.decisions import Ask, End, Step, Wait
from tests.engine import staged
from tests.engine.cases import CASES, CHECKED, EARLY, PR, ROUND_LIMIT, e, facts

LOADED = staged.SchemeCandidate({"task": staged.SCHEMES["task"]})
SCHEME = LOADED._schemes("task")
LIVE = LOADED.live
TABLE = tomllib.loads(staged.SCHEMES["task"].read_text(encoding="utf-8"))["workflows"]["task"]
GATES = {"checks: checks_pending": "checks gate", "merge: needs_work": "merge gate"}


class Overridden(staged.StagedLive):
    """The live settings with the rounds or the passes of some roles replaced."""

    def __init__(self, rounds=None, passes=None):
        super().__init__(LIVE.settings)
        self.own_rounds, self.own_passes = rounds or {}, passes or {}

    def rounds(self, role):
        return self.own_rounds.get(role, super().rounds(role))

    def passes(self, role):
        return self.own_passes.get(role, super().passes(role))


def plain(decision):
    if isinstance(decision, tuple):
        return decision
    kind = type(decision).__name__
    if kind == "Step":
        return kind, decision.name
    if kind == "Wait":
        return kind, GATES.get(decision.step, decision.step)
    if kind == "Ask":
        return kind, decision.step, sorted(decision.options)
    return kind, decision.reason


def decide_task(found, journal, loaded=SCHEME, live=LIVE):
    return plain(interpret.decide(loaded, found, journal, live)[0])


def edited(edit):
    """The staged scheme after `edit` changed a copy of its table."""
    table = copy.deepcopy(TABLE)
    edit(table)
    return scheme.parse("task", table)


# The old case accepts at a head nobody reviewed (`no_go` at h1, the head h3). A review counts only for its head: here the reviews are of h3.
ACCEPT = "owner: accept goes on to checks"
ACCEPTED = EARLY + [e("reviewer", "no_go", "h3")] * 3 + [e("reviewer", "round limit", "h3", "owner", answer="accept")]
CASES = {**CASES, ACCEPT: (CASES[ACCEPT][0], ACCEPTED, CASES[ACCEPT][2])}


# ---- the CASES of the old decider

@pytest.mark.parametrize("name", CASES)
def test_the_next_step(name):
    given, journal, expected = CASES[name]
    assert decide_task(given, journal) == plain(expected)


def test_an_acceptance_does_not_cover_a_head_nobody_reviewed():
    assert decide_task(facts(head="h4"), ACCEPTED) == plain(Step("reviewer"))


@pytest.mark.parametrize("name", CASES)
def test_the_same_journal_replayed_gives_the_same_answer(name):
    given, journal, _ = CASES[name]
    before = copy.deepcopy(journal)
    first = decide_task(given, journal)
    assert decide_task(given, journal) == first
    assert journal == before


# ---- the other decide-level tests of the shipped workflow

def test_per_head_comes_from_settings_and_defaults_to_review_checks_owner_yes():
    under = lambda fact: {id for id, node in SCHEME.nodes.items() if fact in node.per}
    assert under("head") == {"reviewer", "checks", "owner yes on merge"}
    assert under("commit") == {"push"}


def test_a_workflow_whose_per_head_is_only_the_checks_keeps_the_review_on_a_new_head():
    def only_checks(table):
        for id in ("reviewer", "owner yes on merge"):
            del table["nodes"][id]["per"]
    assert decide_task(facts(head="h2"), CHECKED, edited(only_checks)) == plain(Step("checks"))


def test_the_round_limit_comes_from_the_role_settings():
    journal = EARLY + [e("reviewer", "no_go", "h1")]
    assert decide_task(facts(), journal, live=Overridden(rounds={"reviewer": 1})) == plain(Ask("reviewer: round limit", ROUND_LIMIT))


def test_which_results_pass_comes_from_settings():
    assert LIVE.passes("reviewer") == frozenset({"go"})
    assert SCHEME.nodes["checks"].passes == ("passed",)
    strict = Overridden(passes={"reviewer": frozenset({"approved"})})
    assert decide_task(facts(), EARLY + [e("reviewer", "go", "h1")], live=strict) == plain(Ask("reviewer", {}))
    assert decide_task(facts(), EARLY + [e("reviewer", "approved", "h1")], live=strict) == plain(Step("checks"))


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
    assert decide_task(found, journal) == plain(expected)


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
    assert decide_task(facts(**moved), ASKED[name]) == plain(ASKS[name])


@pytest.mark.parametrize("moved", [dict(head="h9"), dict(head="h9", base_ahead=3), dict(head="h9", conflict=True)])
def test_a_question_from_a_per_head_step_stays_open_when_the_head_changes(moved):
    journal = EARLY + [e("reviewer", "escalate", "h1")]
    assert decide_task(facts(**moved), journal) == plain(Ask("reviewer", {}))


def test_after_the_owners_retry_the_base_still_ahead_is_merged():
    journal = EARLY + [e("worker", "ask_owner", "h1"), e("worker", "retry", "h1", "owner", action="retry")]
    assert decide_task(facts(base_ahead=3), journal) == plain(Step("merge base"))
    assert decide_task(facts(base_ahead=3), journal[:-1]) == plain(Ask("worker", {}))


def test_after_the_owners_retry_of_a_forbidden_word_the_base_still_ahead_is_merged():
    journal = ASKED["a forbidden word"] + [e("open PR", "retry", "h1", "owner", action="retry")]
    assert decide_task(facts(base_ahead=3), journal) == plain(Step("merge base"))


def test_a_step_with_no_passing_result_in_settings_never_passes():
    bare = edited(lambda table: table["nodes"]["take task"].update(passes=[]))
    assert decide_task(facts(head=None), [e("take task", "ok")], bare) == plain(Ask("take task", {}))


def test_without_a_round_limit_route_in_settings_the_owner_is_asked_with_no_options():
    """A node without `on_limit` asks about itself: a scheme has no unrouted `<step>: round limit`."""
    unrouted = edited(lambda table: table["nodes"]["reviewer"].pop("on_limit"))
    journal = EARLY + [e("reviewer", "no_go", "h1")]
    assert decide_task(facts(), journal, unrouted, Overridden(rounds={"reviewer": 1})) == plain(Ask("reviewer", {}))


MERGES = [e("merge base", "ok")] * 3
RESOLVES = [e("worker", "done", "h1")] * 3
WORKER_LIMIT = {"one more round": "worker", "stop": "end"}


def test_a_conflict_is_resolved_by_the_worker_and_has_a_limit_from_settings():
    assert TABLE["interrupts"]["conflict"]["to"] == "worker" and LIVE.rounds("worker") == 3
    journal = EARLY[:3] + RESOLVES
    assert decide_task(facts(conflict=True), journal[:5]) == plain(Step("worker"))
    assert decide_task(facts(conflict=True), journal) == plain(Ask("worker: round limit", WORKER_LIMIT))


def test_no_conflict_no_limit():
    """The old test's journal without `branch` is none a scheme run can write: `branch` is in it here."""
    assert decide_task(facts(), EARLY[:2] + MERGES) == plain(Step("worker"))
    assert decide_task(facts(head="h1"), EARLY[:3] + RESOLVES) == plain(Step("push"))


def test_the_owner_answers_the_worker_limit_of_a_conflict():
    journal = EARLY[:3] + RESOLVES
    stop = journal + [e("worker", "round limit", None, "owner", answer="stop")]
    retry = journal + [e("worker", "round limit", None, "owner", answer="one more round")]
    assert decide_task(facts(conflict=True), stop) == plain(End("stop"))
    assert decide_task(facts(conflict=True), retry) == plain(Step("worker"))


def test_the_conflict_route_and_per_head_are_settings_not_code():
    elsewhere = edited(lambda table: table["interrupts"]["conflict"].update(to="reviewer"))
    assert decide_task(facts(conflict=True), CHECKED, elsewhere) == plain(Step("reviewer"))
    assert decide_task(facts(conflict=True), CHECKED) == plain(Step("worker"))


def conflict_to(table, node, **interrupt):
    table["nodes"]["base conflict"] = node
    table["interrupts"]["conflict"] = {"phase": "after", "when": "conflict", "to": "base conflict", "order": 3, **interrupt}


def test_a_conflict_route_to_end_ends():
    ends = edited(lambda table: conflict_to(table, {"kind": "end", "reason": "base conflict"}))
    assert decide_task(facts(conflict=True), CHECKED, ends) == plain(End("base conflict"))


ON_CONFLICT = {"merge it": "merge base", "give up": "end"}


def asking(table):
    conflict_to(table, {"kind": "ask", "options": list(ON_CONFLICT)}, when="conflict && result('base conflict') != 'merge it'")
    table["nodes"]["given up"] = {"kind": "end", "reason": "give up"}
    table["edges"]["base conflict: merge it"] = {"from": "base conflict", "to": "merge base", "when": "result == 'merge it'"}
    table["edges"]["base conflict: give up"] = {"from": "base conflict", "to": "given up"}


def test_a_conflict_route_that_asks_asks_with_its_options():
    assert decide_task(facts(conflict=True), CHECKED, edited(asking)) == plain(Ask("base conflict", ON_CONFLICT))


def test_the_owners_answer_to_a_conflict_question_is_followed():
    workflow = edited(asking)
    merge = CHECKED + [e("base conflict", "merge it", None, "owner")]
    assert decide_task(facts(conflict=True), merge, workflow) == plain(Step("merge base"))
    assert decide_task(facts(conflict=True), merge + [e("merge base", "ok")], workflow) == plain(Ask("base conflict", ON_CONFLICT))
    stop = CHECKED + [e("base conflict", "give up", None, "owner")]
    assert decide_task(facts(conflict=True), stop, workflow) == plain(End("give up"))


RENAMED = {"open PR": "open request", "owner yes on merge": "approve", "checks": "ci", "merge base": "sync", "merge": "ship"}


def renamed(value):
    """`value` with the old step names replaced: a name, a `name: ...` key, or a quoted name in a condition."""
    if isinstance(value, dict):
        return {renamed(k): renamed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [renamed(v) for v in value]
    if not isinstance(value, str):
        return value
    for old, new in RENAMED.items():
        if value == old or value.startswith(old + ":"):
            return new + value[len(old):]
    for old, new in RENAMED.items():
        value = value.replace(f"('{old}')", f"('{new}')")
    return value


@pytest.mark.parametrize("name", CASES)
def test_a_workflow_with_renamed_steps_decides_as_the_shipped_one(name):
    given, journal, expected = CASES[name]
    workflow = scheme.parse("task", renamed(TABLE))
    renamed_journal = [{**entry, "step": renamed(entry["step"])} if "step" in entry else entry for entry in journal]
    kind, node, *options = plain(expected)
    node = node if node in ("checks gate", "merge gate") else renamed(node)      # the gates are not among the renamed steps
    assert decide_task(given, renamed_journal, workflow) == (kind, node, *options)


def test_merge_waits_for_unanswered_threads_in_the_shipped_task_workflow():
    given = facts(needs_work=(("t", "c", "u"),), **PR)
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner")]
    assert decide_task(given, journal) == plain(Wait("merge: needs_work"))
    assert decide_task(facts(**PR), journal) == plain(Step("merge"))


def test_merge_does_not_wait_for_threads_when_the_setting_is_off():
    class Off(staged.StagedLive):
        def setting(self, key):
            return False if key == "merge_waits_for_threads" else super().setting(key)

    given = facts(needs_work=(("t", "c", "u"),), **PR)
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner")]
    assert decide_task(given, journal, live=Off(LIVE.settings)) == plain(Step("merge"))


def test_push_failures_route_back_to_the_worker_in_the_shipped_workflow():
    assert decide_task(facts(), EARLY[:4] + [e("push", "moved", "h1")]) == plain(Step("worker"))
    assert decide_task(facts(), EARLY[:4] + [e("push", "changed", "h1")]) == plain(Step("worker"))


ABORT = {"aborted": "merge base", "reason": "the base conflicts", "source": "engine"}
BEGIN = {"started": "worker", "handle": "w", "source": "engine"}
CONFLICT_RUN = [ABORT, BEGIN, e("worker", "done", "h1")]
CONFLICT_LIMIT = {"one more round": "worker", "stop": "end"}
CONFLICT_INTERRUPTS = ("conflict: limit", "conflict: redo limit")


def conflicts_of(limit):
    def edit(table):
        for id in CONFLICT_INTERRUPTS:
            when = table["interrupts"][id]["when"]
            table["interrupts"][id]["when"] = when.replace("fired('conflict') >= 5", f"fired('conflict') >= {limit}")
    return edited(edit)


def test_base_conflicts_do_not_use_up_the_rounds_of_the_worker():
    journal = EARLY + [e("reviewer", "no_go", "h1")] + CONFLICT_RUN * 3
    assert decide_task(facts(conflict=True), journal) == plain(Step("worker"))


def test_the_conflicts_in_a_row_have_a_limit_of_their_own_from_settings():
    for id in CONFLICT_INTERRUPTS:
        assert "fired('conflict') >= 5" in TABLE["interrupts"][id]["when"]
    workflow = conflicts_of(2)
    assert decide_task(facts(conflict=True), EARLY + CONFLICT_RUN * 1, workflow) == plain(Step("worker"))
    assert decide_task(facts(conflict=True), EARLY + CONFLICT_RUN * 2, workflow) == plain(Ask("base conflict: round limit", CONFLICT_LIMIT))


def test_three_no_go_rounds_still_ask_the_worker_limit():
    journal = EARLY + [e("checks", "failed", "h1"), e("worker", "done", "h1")] * 3
    assert decide_task(facts(conflict=True), journal) == plain(Ask("worker: round limit", WORKER_LIMIT))


def test_a_clean_merge_restarts_the_conflict_count():
    workflow = conflicts_of(2)
    journal = EARLY[:2] + CONFLICT_RUN + [e("merge base", "ok")] + [e("merge base", "ok")] + CONFLICT_RUN
    assert decide_task(facts(conflict=True), journal, workflow) == plain(Step("worker"))
    assert decide_task(facts(conflict=True), EARLY[:2] + CONFLICT_RUN + [e("merge base", "ok")] + CONFLICT_RUN, workflow) \
        == plain(Ask("base conflict: round limit", CONFLICT_LIMIT))


def test_the_owner_answers_the_conflict_limit():
    workflow = conflicts_of(2)
    journal = EARLY + CONFLICT_RUN * 2
    stop = journal + [e("base conflict", "round limit", None, "owner", answer="stop")]
    retry = journal + [e("base conflict", "round limit", None, "owner", answer="one more round")]
    assert decide_task(facts(conflict=True), stop, workflow) == plain(End("stop"))
    assert decide_task(facts(conflict=True), retry, workflow) == plain(Step("worker"))
    assert decide_task(facts(conflict=True), retry + CONFLICT_RUN, workflow) == plain(Step("worker"))


ABORTED_LIMIT = EARLY[:3] + RESOLVES + [e("worker", "done", "h1"), {"aborted": "merge base"}]


@pytest.mark.parametrize("answer, expected", [("one more round", Step("worker")), ("stop", End("stop"))])
def test_the_owners_answer_to_a_round_limit_after_an_aborted_base_merge_is_no_conflict_run(answer, expected):
    assert decide_task(facts(conflict=True), ABORTED_LIMIT) == plain(Ask("worker: round limit", WORKER_LIMIT))
    journal = ABORTED_LIMIT + [e("worker", "round limit", None, "owner", answer=answer)]
    assert decide_task(facts(conflict=True), journal) == plain(expected)


@pytest.mark.parametrize("name", CASES)
def test_decide_ignores_waiting(name):
    given, journal, expected = CASES[name]
    noted = [x for entry in journal for x in (entry, {"waiting": "worker", "reason": "no model is open: x", "source": "engine"})]
    assert decide_task(given, noted) == plain(expected)


# ---- behaviour of the shipped workflow that the old tests left to `decide`'s code

SPLIT = EARLY[:3] + [e("worker", "split", "h1", data={"tasks": ["a"]})]
SPLIT_YES = SPLIT + [e("worker", "split", "h1", "owner", answer="yes")]


def test_a_split_is_asked_made_and_ends_the_task():
    assert decide_task(facts(), SPLIT) == plain(Ask("worker: split", {"yes": "", "no": ""}))
    for moved in (dict(), dict(base_ahead=2), dict(conflict=True), dict(base_ahead=2, conflict=True)):
        assert decide_task(facts(**moved), SPLIT_YES) == plain(Step("split task"))
    made = SPLIT_YES + [e("split task", "ok", "h1")]
    assert decide_task(facts(closed=True), made) == plain(End("split into sub-tasks"))


def test_a_split_made_in_part_is_written_again_and_then_asked_about():
    partial = [e("split task", "partial", "h1")]
    assert decide_task(facts(), SPLIT_YES + partial) == plain(Step("split task"))
    assert decide_task(facts(), SPLIT_YES + partial * 3) == plain(Ask("split task: round limit", {"one more round": "", "stop": ""}))


def test_a_blocked_task_waits_before_its_first_step():
    blocked = facts(head=None, blocked=(2,))
    assert decide_task(blocked, []) == plain(Wait("blocked"))
    assert decide_task(blocked, EARLY[:1]) == plain(Step("branch"))


def test_a_pull_request_on_another_base_than_wanted_is_retargeted_until_the_merge():
    moved = facts(wanted="other", **PR)
    assert interpret.decide(SCHEME, moved, CHECKED, LIVE)[0] == Step("retarget", via="retarget")
    assert decide_task(moved, CHECKED + [e("retarget", "ok", "h1", via="retarget")]) == plain(Step("retarget"))
    merged = CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")]
    assert decide_task(moved, merged) == plain(Step("task status: done"))


@pytest.mark.parametrize("result", ["behind", "changed"])
def test_a_merge_that_found_the_target_moved_merges_the_base_again(result):
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", result, "h1")]
    assert decide_task(facts(**PR), journal) == plain(Step("merge base"))
    assert decide_task(facts(closed=True, **PR), journal) == plain(End("task closed"))


@pytest.mark.parametrize("result", ["unchecked", "closed", "refused"])
def test_a_merge_nobody_vouched_for_is_a_question_also_for_a_closed_task(result):
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", result, "h1")]
    assert decide_task(facts(closed=True, **PR), journal) == plain(Ask("merge", {}))


def test_a_task_delivered_into_its_epic_branch_skips_the_status_and_the_closing():
    merged = CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")]
    assert decide_task(facts(in_epic_branch=True, **PR), merged) == plain(End("done"))


def test_a_task_waits_for_the_earlier_members_of_its_epic_before_the_merge():
    journal = CHECKED + [e("owner yes on merge", "yes", "h1", "owner")]
    assert decide_task(facts(earlier_members_pending=True, **PR), journal) == plain(Wait("merge: needs_work"))


def test_a_conflict_in_the_first_merge_of_the_base_goes_on_to_the_push():
    journal = EARLY[:2] + CONFLICT_RUN + [e("merge base", "ok")]
    assert decide_task(facts(), journal) == plain(Step("push"))


def test_the_asks_and_the_status_moves_keep_their_names():
    for id in ("worker: split", "worker: round limit", "reviewer: round limit", "base conflict: round limit"):
        assert SCHEME.nodes[id].kind == "ask"
    assert (SCHEME.nodes["take task"].do, SCHEME.nodes["take task"].args) == ("set status", {"status": "taken"})
    assert (SCHEME.nodes["task status: done"].do, SCHEME.nodes["task status: done"].args) == ("set status", {"status": "done"})


RETRIED = [e("worker", "ask_owner", "h1"), e("worker", "retry", "h1", "owner", action="retry")]
FIRST_MERGES = {
    "the first merge was clean": CHECKED[:5],
    "the first merge was a conflict, so the worker never had a visit": CHECKED[:2] + CONFLICT_RUN + [e("merge base", "ok")] + CHECKED[4:5],
}


@pytest.mark.parametrize("name", FIRST_MERGES)
def test_a_conflict_of_a_later_merge_of_the_base_does_not_skip_the_retried_worker(name):
    behind = FIRST_MERGES[name] + CHECKED[5:] + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "behind", "h1")]
    journal = behind + CONFLICT_RUN + [e("merge base", "ok")]
    assert decide_task(facts(**PR), journal) == plain(Step("worker"))
    assert decide_task(facts(**PR), journal + RETRIED[:1]) == plain(Ask("worker", {}))
    assert decide_task(facts(**PR), journal + RETRIED) == plain(Step("worker"))


def test_a_conflict_of_a_redone_merge_before_the_worker_ran_does_not_skip_the_worker():
    journal = EARLY[:3] + CONFLICT_RUN + [e("merge base", "ok", via="redo")]
    assert decide_task(facts(), journal) == plain(Step("worker"))
    assert decide_task(facts(), journal + RETRIED) == plain(Step("worker"))


# ---- a base that moved under a conflict

APPROVED = CHECKED[5:] + [e("owner yes on merge", "yes", "h1", "owner")]
WORKER_AT_LIMIT = EARLY[:3] + RESOLVES + CHECKED[4:]
WRONG_BASE = {
    "the worker has rounds left": CHECKED,
    "the worker is at its round limit": WORKER_AT_LIMIT,
    "the conflicts are at their limit": EARLY + CONFLICT_RUN * 5,
}


@pytest.mark.parametrize("name", WRONG_BASE)
def test_a_wrong_base_is_retargeted_before_a_conflict_of_a_moved_base_is_handled(name):
    found = facts(wanted="other", conflict=True, base_ahead=1, **PR)
    assert interpret.decide(SCHEME, found, WRONG_BASE[name], LIVE)[0] == Step("retarget", via="retarget")


# The merge gate holds the run on the unanswered threads: the `after` conflict interrupts do not act there, only the `redo` ones.
HELD_GATE = dict(needs_work=(("t", "c", "u"),), **PR)


def held(journal, base_ahead, loaded=SCHEME):
    return interpret.decide(loaded, facts(conflict=True, base_ahead=base_ahead, **HELD_GATE), journal, LIVE)[0]


def test_a_conflict_of_a_moved_base_goes_to_the_worker_while_a_gate_holds():
    journal = CHECKED + APPROVED[-1:]
    assert plain(held(journal, 0)) == plain(Wait("merge: needs_work"))
    assert plain(held(journal, 1)) == plain(Step("worker"))


def test_a_conflict_of_a_moved_base_asks_at_the_worker_limit_while_a_gate_holds():
    journal = WORKER_AT_LIMIT + APPROVED[-1:]
    assert plain(held(journal, 0)) == plain(Wait("merge: needs_work"))
    assert plain(held(journal, 1)) == plain(Ask("worker: round limit", WORKER_LIMIT))


def test_a_conflict_of_a_moved_base_asks_at_the_conflict_limit_while_a_gate_holds():
    journal = EARLY + CONFLICT_RUN * 2 + CHECKED[5:] + APPROVED[-1:]
    workflow = conflicts_of(2)
    assert plain(held(journal, 0, workflow)) == plain(Wait("merge: needs_work"))
    assert plain(held(journal, 1, workflow)) == plain(Ask("base conflict: round limit", CONFLICT_LIMIT))


# A run is journalled with the `via` of the step that was decided, as the daemon writes it: those of the `redo` interrupt count as conflicts.

@pytest.mark.parametrize("name", ["task", "task local"])
def test_the_conflict_runs_of_a_moved_base_count_up_to_the_conflict_limit(name):
    loaded = staged.SchemeCandidate({name: staged.SCHEMES[name]})
    found = facts(conflict=True, base_ahead=1)
    journal = list(EARLY[:3])
    for _ in range(5):
        step = interpret.decide(loaded._schemes(name), found, journal, loaded.live)[0]
        assert plain(step) == plain(Step("worker"))
        journal += [BEGIN, e("worker", "done", "h1", via=step.via)]
    decision = interpret.decide(loaded._schemes(name), found, journal, loaded.live)[0]
    assert plain(decision) == plain(Ask("base conflict: round limit", CONFLICT_LIMIT))


# ---- the architect role decides a worker's split (the shipped scheme, through the engine)

from singlepane.engine import run
from singlepane.engine.journal import Journal
from tests.engine import test_qa_prompt as prompt
from tests.engine import test_run as base

PARTS = [{"title": "Parse the file", "body": "Read it.", "result": "a file gives records"},
         {"title": "Show the records", "body": "List them.", "result": "the list shows every record", "needs": [0]}]
WORKER_SPLIT = ("split", {"summary": "two mechanisms", "tasks": [{"title": "old", "body": ""}]})


class SplitStop(base.Crash):
    """Raised by the fake tracker when `split task` reaches the tracker: the test has seen what it came for."""


class SplitTracker(base.Tracker):
    def split(self, number, tasks):
        self.w.split_calls = getattr(self.w, "split_calls", []) + [[t["title"] for t in tasks]]
        raise SplitStop()


def architect_engine(tmp_path, script, confirm="owner"):
    loaded = prompt.load(tmp_path, f'[repository_defaults.cards]\nconfirm = "{confirm}"\n')
    world = base.World(tmp_path)
    agent = base.Agent(world, script)
    engine = run.Engine(loaded, base.REPOSITORY, SplitTracker(world), base.Host(world), base.Git(world), agent,
                        state=tmp_path / "state", choose=base.PICK)
    return world, agent, engine


def drive_until(engine, stop, limit=40):
    """The outcomes of the steps until `stop(outcome)` holds (the outcome that held is the last)."""
    seen = []
    for _ in range(limit):
        seen.append(base.engine_step(engine))
        if stop(seen[-1]):
            return seen
    raise AssertionError([base.label(o) for o in seen])


def asked(name):
    return lambda outcome: isinstance(outcome.decision, Ask) and outcome.decision.step == name


def stepped(name):
    return lambda outcome: getattr(outcome.decision, "name", None) == name and outcome.result != "started"


def test_a_worker_split_goes_to_the_architect(tmp_path):
    world, agent, engine = architect_engine(tmp_path, {"worker": [WORKER_SPLIT], "architect": [("refuse", {"reason": "one mechanism"})]})
    seen = [base.label(o) for o in drive_until(engine, lambda o: base.label(o) == ("architect", "refuse"))]
    assert seen[-3:] == [("worker", "split"), ("architect", "started"), ("architect", "refuse")]


def test_after_a_refuse_the_workers_summary_reaches_the_pr_body(tmp_path):
    script = {"worker": [WORKER_SPLIT, ("done", {"summary": "Kept whole: the architect found one mechanism."})],
              "architect": [("refuse", {"reason": "one mechanism"})], "reviewer": [("go", {})]}
    world, agent, engine = architect_engine(tmp_path, script)
    drive_until(engine, lambda o: base.label(o) == ("open PR", "ok"))
    assert "Kept whole: the architect found one mechanism." in world.opened[1]


def test_architect_refuse_returns_to_the_worker_with_the_reason_in_its_prompt(tmp_path):
    script = {"worker": [WORKER_SPLIT, ("done", {})], "architect": [("refuse", {"reason": "the card fits one cycle"})]}
    world, agent, engine = architect_engine(tmp_path, script)
    drive_until(engine, lambda o: base.label(o) == ("worker", "done") and len(agent.started) == 3)
    assert [m["role"] for m in agent.started] == ["worker", "architect", "worker"]
    assert "the card fits one cycle" in agent.started[2]["prompt"]


def test_architect_split_with_confirm_owner_asks_with_the_parts_shown(tmp_path):
    world, agent, engine = architect_engine(tmp_path, {"worker": [WORKER_SPLIT], "architect": [("split", {"tasks": PARTS})]})
    drive_until(engine, asked("worker: split"))
    question = [e for e in base.journal(tmp_path).read() if "asked" in e][-1]
    assert question["asked"] == "worker: split"
    assert question["shows"] == "- Parse the file — a file gives records\n- Show the records — the list shows every record"


def test_architect_split_with_confirm_none_runs_split_task(tmp_path):
    world, agent, engine = architect_engine(tmp_path, {"worker": [WORKER_SPLIT], "architect": [("split", {"tasks": PARTS})]}, confirm="none")
    with pytest.raises(SplitStop):
        drive_until(engine, lambda o: False)
    assert world.split_calls == [["Parse the file", "Show the records"]]       # the parts of the architect, not the worker's `old`
    assert not any("asked" in e for e in base.journal(tmp_path).read())


def test_an_invalid_result_runs_the_architect_again_then_asks_the_owner_after_its_rounds(tmp_path):
    one_part = ("split", {"tasks": PARTS[:1]})
    world, agent, engine = architect_engine(tmp_path, {"worker": [WORKER_SPLIT], "architect": [one_part] * 3})
    seen = drive_until(engine, asked("architect: round limit"))
    assert [base.label(o) for o in seen if o.result == "invalid result"] == [("architect", "invalid result")] * 3
    assert [m["role"] for m in agent.started] == ["worker", "architect", "architect", "architect"]


@pytest.mark.parametrize("confirm", ["owner", "none"])
def test_a_conflict_while_split_task_is_next_starts_nothing_else(tmp_path, confirm):
    world, agent, engine = architect_engine(tmp_path, {"worker": [WORKER_SPLIT, ("done", {})], "architect": [("split", {"tasks": PARTS})]}, confirm=confirm)
    drive_until(engine, lambda o: base.label(o) == ("architect", "split"))
    world.conflict = True
    if confirm == "owner":
        drive_until(engine, asked("worker: split"))
        base.journal(tmp_path).append({"step": "worker: split", "result": "yes", "head": None, "source": "owner"})
    with pytest.raises(SplitStop):
        drive_until(engine, lambda o: False)
    steps = [e["step"] for e in base.journal(tmp_path).read() if "step" in e]
    assert steps.count("worker") == 1 and steps.count("merge base") == 1 and "setup" not in steps
    assert [m["role"] for m in agent.started] == ["worker", "architect"]


def test_split_task_takes_the_architects_parts_not_an_older_worker_split(tmp_path):
    entries = [{"step": "worker", "result": "split", "source": "role", "data": {"tasks": ["old one", "old two"]}},
               {"step": "architect", "result": "split", "source": "role", "data": {"tasks": PARTS}}]
    assert [t["title"] for t in run.split_tasks(entries)] == ["Parse the file", "Show the records"]
    assert run.split_tasks(entries)[1]["needs"] == [0]
