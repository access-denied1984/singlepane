"""The interpreter of a scheme (singlepane/engine/interpret.py): the chain from the frontier, `per`, questions, rounds."""
import copy
from dataclasses import replace

from singlepane.engine import journal_facts  # noqa: F401  (registers the facts)
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.interpret import Env, Live, active_tokens, current_round, decide, replay
from singlepane.engine.per import work_digest
from singlepane.engine.ports import Facts, Task
from singlepane.engine.scheme import parse


class FakeLive:
    def passes(self, role):
        return frozenset({"worker": ["ok"]}.get(role, ()))

    def rounds(self, role):
        return None

    def setting(self, key):
        return None

    def setting_known(self, key):
        return False


LIVE = FakeLive()


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def scheme(gate=False, **over):
    t = {
        "start": "take",
        "nodes": {
            "take": {"kind": "action", "do": "take", "passes": ["ok"], "next": "work"},
            "work": {"kind": "role", "role": "worker", "next": "push"},
            "push": {"kind": "action", "do": "push", "passes": ["ok"], "next": "review"},
            "review": {"kind": "role", "role": "reviewer", "passes": ["go"], "per": ["head"], "next": "checks"},
            "checks": {"kind": "wait", "until": "checks == 'passed'", "next": "owner" if gate else "merge"},
            "owner": {"kind": "ask", "options": ["yes", "no"], "passes": ["yes"], "per": ["head"], "next": "merge"},
            "merge": {"kind": "action", "do": "merge", "passes": ["ok"], "next": "done"},
            "done": {"kind": "end", "reason": "done"},
        },
        "edges": {
            "no_go": {"from": "review", "to": "work", "when": "result == 'no_go'", "order": 1, "return": True},
        },
    }
    t.update(over)
    return parse("task", t)


def e(step, result, head=None, **more):
    return {"step": step, "result": result, "head": head, **more}


def go(entries, f=None, s=None):
    return decide(s or scheme(), f or facts(), entries, LIVE)


EARLY = [e("take", "ok"), e("work", "ok", "h1"), e("push", "ok", "h1")]
REVIEWED = EARLY + [e("review", "go", "h1")]


def test_first_node_is_the_start():
    assert go([]) == [Step("take")]


def test_a_passing_result_goes_to_next():
    assert go([e("take", "ok")]) == [Step("work")]
    assert go(EARLY) == [Step("review")]


def test_a_result_no_edge_routes_asks_the_owner():
    assert go(EARLY + [e("review", "weird", "h1")]) == [Ask("review", {})]


def test_a_failed_result_is_a_gate_not_a_question():
    journal = EARLY + [e("review", "failed", "h1")]
    assert go(journal) == [Ask("review", {})]
    assert go(journal, facts(head="h2")) == [Step("review")]       # a gate is stale with the head; a question is not


def test_per_head_sends_the_token_back_to_the_first_stale_visit():
    assert go(REVIEWED, facts(head="h1", checks="passed")) == [Step("merge")]
    assert go(REVIEWED, facts(head="h2", checks="passed")) == [Step("review")]


def test_a_visit_that_took_a_return_edge_is_not_stale():
    journal = EARLY + [e("review", "no_go", "h1")]
    assert go(journal, facts(head="h2")) == [Step("work")]
    assert go(journal) == [Step("work")]


def test_the_round_end_ignores_per():
    journal = REVIEWED + [e("merge", "ok", "h1")]
    assert go(journal, facts(head="h2", checks="passed")) == [End("done")]


def test_a_wait_holds_while_its_until_is_false_and_passes_when_true():
    assert go(REVIEWED, facts(checks="pending")) == [Wait("checks")]
    assert go(REVIEWED, facts(checks="passed")) == [Step("merge")]


def test_xor_takes_the_first_true_edge_then_the_default():
    s = parse("task", {"start": "take", "nodes": {
        "take": {"kind": "action", "do": "t", "passes": ["ok"], "next": "pick"},
        "pick": {"kind": "xor"},
        "merge": {"kind": "action", "do": "merge"},
        "push": {"kind": "action", "do": "push"}},
        "edges": {"a": {"from": "pick", "to": "merge", "when": "base == 'main'", "order": 1},
                  "b": {"from": "pick", "to": "push"}}})
    journal = [e("take", "ok")]
    assert go(journal, facts(base="main"), s) == [Step("merge")]
    assert go(journal, facts(base="master"), s) == [Step("push")]


def test_a_gate_ask_is_the_decision_when_no_answer_is_there():
    assert go(REVIEWED, facts(checks="passed"), scheme(gate=True)) == [Wait("owner")]


def test_a_recorded_yes_for_the_head_goes_on_and_for_another_head_does_not():
    s = scheme(gate=True)
    journal = REVIEWED + [e("owner", "yes", "h1")]
    assert go(journal, facts(checks="passed"), s) == [Step("merge")]
    assert go(journal, facts(head="h2", checks="passed"), s) == [Step("review")]
    assert go(EARLY + [e("review", "go", "h2"), e("owner", "yes", "h1")], facts(head="h2", checks="passed"), s) == [Wait("owner")]


def test_a_question_stays_when_the_head_moves():
    journal = EARLY + [e("review", "weird", "h1")]
    assert go(journal, facts(head="h2")) == [Ask("review", {})]


def test_an_ask_without_passes_is_a_question_with_its_options():
    s = parse("task", {"start": "take", "nodes": {
        "take": {"kind": "action", "do": "t", "passes": ["ok"], "per": ["head"]},
        "limit": {"kind": "ask", "options": ["go on", "stop"]}},
        "edges": {"q": {"from": "take", "to": "limit"}}})
    assert go([e("take", "ok", "h1")], facts(head="h2"), s) == [Ask("limit", {"go on": "", "stop": ""})]


def test_a_held_question_comes_first_and_a_later_step_takes_it_back():
    journal = REVIEWED + [{"asked": "forbidden word", "options": {"stop": "end"}, "source": "guard"}]
    assert go(journal) == [Ask("forbidden word", {"stop": "end"})]
    assert go(journal + [e("review", "go", "h1")], facts(checks="passed")) == [Step("merge")]
    assert go(REVIEWED + [{"asked": "x", "source": "role"}], facts(checks="passed")) == [Step("merge")]


def test_a_stop_ends():
    journal = REVIEWED + [{"action": "stop"}]
    assert go(journal) == [End("stopped by the owner")]


def test_an_end_reason_defaults_to_step_and_result():
    s = scheme(nodes={**{k: {"kind": "action", "do": "x", "passes": ["ok"]} for k in ("take",)},
                      "work": {"kind": "role", "role": "worker"}, "done": {"kind": "end"}},
               edges={"a": {"from": "take", "to": "work"}, "b": {"from": "work", "to": "done"}})
    assert go([e("take", "ok"), e("work", "ok", "h1")], None, s) == [End("work: ok")]


def test_current_round_again_and_starts_when():
    s = scheme(again_when="head", starts_when="unreviewed")
    first = [e("take", "ok"), e("review", "go", "h1"), {"ended": "done", "again": "h1"}]
    assert current_round(s, facts(head="h1"), first) == ([], End("done"))
    assert current_round(s, facts(head="h2"), first) == ([], None)
    second = first + [e("take", "ok", "h2")]
    assert current_round(s, facts(head="h2"), second) == ([e("take", "ok", "h2")], None)
    assert current_round(s, facts(head="h2", reviewed=True), first)[1] == End("done")
    assert current_round(s, facts(reviewed=True), [])[1] == End("nothing to do")
    assert current_round(s, facts(reviewed=True), [e("take", "ok")])[1] is None
    assert current_round(s, facts(), [])[1] is None
    assert decide(s, facts(head="h2"), first, LIVE) == [Step("take")]
    assert decide(s, facts(head="h1"), first, LIVE) == [End("done")]


def test_active_tokens_is_one_empty_token():
    assert active_tokens(scheme(), facts(), []) == [""]
    assert Live is not None


def test_decide_is_pure():
    journal = REVIEWED + [{"torn": 1}, "junk"]
    before = copy.deepcopy(journal)
    f = facts(checks="passed")
    assert go(journal, f) == go(journal, f) == [Step("merge")]
    assert journal == before


def test_threads_per_compares_the_digest_of_new_work_with_the_recorded_empty():
    s = parse("task", {"start": "take", "nodes": {"take": {"kind": "action", "do": "t", "passes": ["ok"], "per": ["threads"], "next": "work"},
                                                  "work": {"kind": "role", "role": "worker"}}})
    journal = [e("take", "ok", per={"threads": ""})]
    work = (("t1", "c1", "u1"),)
    assert work_digest(work) != ""
    assert go(journal, facts(needs_work=work), s) == [Step("take")]
    assert go(journal, facts(), s) == [Step("work")]


def test_a_round_whose_edge_leads_to_an_end_ends_though_per_went_stale():
    s = parse("task", {"start": "review", "nodes": {
        "review": {"kind": "role", "role": "reviewer", "passes": ["go"], "per": ["head"], "next": "done"},
        "stopped": {"kind": "end"}, "done": {"kind": "end", "reason": "done"}},
        "edges": {"skip": {"from": "review", "to": "stopped", "when": "result == 'skip'", "order": 1}}})
    journal = [e("review", "skip", "h1")]
    assert go(journal, facts(head="h2"), s) == [End("review: skip")]


def test_a_pending_return_edge_wins_over_a_stale_visit_before_it():
    s = scheme()
    s.nodes["push"] = replace(s.nodes["push"], per=("head",))
    journal = EARLY + [e("review", "no_go", "h1")]
    assert go(journal, facts(head="h2"), s) == [Step("work")]


def test_stale_reads_whether_the_latest_entry_of_a_node_recorded_a_per_value_that_changed():
    s = scheme()
    s.nodes["push"] = replace(s.nodes["push"], per=("head",))
    r = replay(s, EARLY, LIVE)
    assert Env(facts(head="h1"), r).call("stale", ("push",)) is False
    assert Env(facts(head="h2"), r).call("stale", ("push",)) is True
    assert Env(facts(head="h2"), r).call("stale", ("work",)) is False       # no `per`
    assert Env(facts(head="h2"), replay(s, [], LIVE)).call("stale", ("push",)) is False      # never visited


def test_stale_sees_a_visit_the_path_has_since_cut_back():
    s = scheme()
    s.nodes["push"] = replace(s.nodes["push"], per=("head",))
    journal = EARLY + [e("take", "ok")]        # `take` again cuts the path back to it; `push` is still its latest entry
    r = replay(s, journal, LIVE)
    assert r.latest("push") is None
    assert Env(facts(head="h2"), r).call("stale", ("push",)) is True


def test_touched_glob_double_star():
    from singlepane.engine import cel
    env = Env(facts(changed_paths=("a/b/c.py", "x.md")))
    assert cel.evaluate(cel.parse("touched('a/**')"), env) is True
    assert cel.evaluate(cel.parse("touched('b/**')"), env) is False
    assert cel.evaluate(cel.parse("touched('*.md')"), env) is True
    assert cel.evaluate(cel.parse("touched('a/**') && !touched('b/**')"), env) is True


def test_a_commit_that_moved_sends_the_token_back_to_the_first_stale_visit_under_per_commit():
    s = scheme()
    s.nodes["push"] = replace(s.nodes["push"], per=("commit",))
    journal = [e("take", "ok"), e("work", "ok"), e("push", "ok", per={"commit": "c1"})]
    assert go(journal, facts(commit="c1"), s) == [Step("review")]
    assert go(journal, facts(commit="c2"), s) == [Step("push")]


def test_cleanup_entries_after_an_ended_are_no_round():
    s = scheme(again_when="head", on_end="cleanup")
    ended = [e("take", "ok"), e("review", "go", "h1"), {"ended": "done", "again": "h1"},
             {"started": "cleanup"}, e("cleanup", "ok", "h1")]
    assert go(ended, facts(head="h1"), s) == [End("done")]
    assert go(ended, facts(head="h2"), s) == [Step("take")]


def setup_scheme():
    return parse("task", {"start": "take", "nodes": {
        "take": {"kind": "action", "do": "take", "passes": ["ok"], "next": "setup"},
        "setup": {"kind": "action", "do": "setup", "passes": ["ok"], "per": ["setup"], "next": "work"},
        "work": {"kind": "role", "role": "worker", "passes": ["ok", "split"], "next": "done"},
        "ask": {"kind": "ask", "options": ["yes", "no"]},
        "done": {"kind": "end", "reason": "done"}},
        "edges": {"split": {"from": "work", "to": "ask", "when": "result == 'split'", "order": 1},
                  "no": {"from": "ask", "to": "work", "when": "result == 'no'", "order": 1, "return": True}}})


def test_a_stale_setup_does_not_take_back_an_open_question_and_runs_first_after_the_answer():
    s, mark = setup_scheme(), "a" * 64
    entries = [e("take", "ok"), e("setup", "ok", "h1", per={"setup": mark}), e("work", "split", "h1")]
    stale = facts(no_setup=False, setup_mark="")
    assert [type(d) for d in go(entries, stale, s)] == [Ask]                       # the open question is not taken back
    answered = entries + [e("ask", "no", "h1", source="owner")]
    assert go(answered, stale, s) == [Step("setup")]                               # setup runs first, then the worker


def test_work_the_snapshot_has_seen_is_not_new_and_work_it_has_not_is():
    from singlepane.engine.per import new_work
    work = (("t1", "c1", "u1"), ("t2", "c2", "u2"))
    assert new_work(work, [{"started": "a", "snapshot": {"t1": {"c1": "u1"}}}]) == (("t2", "c2", "u2"),)
    assert new_work(work, []) == work
    assert work_digest(()) == ""
    assert work_digest(work) == work_digest(tuple(reversed(work))) != ""
    assert len(work_digest(work)) == 16
