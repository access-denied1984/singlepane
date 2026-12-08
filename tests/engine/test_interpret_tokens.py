"""Tokens of a scheme: a fork makes one token per branch, a join gathers them (singlepane/engine/interpret.py, replay.py)."""
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.interpret import active_tokens, decide
from singlepane.engine.replay import replay
from singlepane.engine.scheme import parse

from tests.engine.test_interpret_limits import LIVE, facts

A, B = "fork/a", "fork/b"


def scheme():
    return parse("task", {
        "start": "start",
        "nodes": {
            "start": {"kind": "action", "do": "take", "passes": ["ok"], "next": "fork"},
            "fork": {"kind": "fork"},
            "review a": {"kind": "role", "role": "reviewer", "next": "join"},
            "review b": {"kind": "role", "role": "reviewer", "next": "join"},
            "join": {"kind": "join", "join": {"of": "fork"}},
            "done": {"kind": "end", "reason": "done"},
        },
        "edges": {
            "a": {"from": "fork", "to": "review a"},
            "b": {"from": "fork", "to": "review b"},
            "after": {"from": "join", "to": "done"},
        },
        "interrupts": {},
    })


def e(step, result, token=None, **more):
    return {"step": step, "result": result, **({"token": token} if token else {}), **more}


def go(entries):
    return decide(scheme(), facts(), entries, LIVE)


START = [e("start", "ok")]


def test_a_fork_gives_two_step_decisions_with_two_tokens():
    assert go(START) == [Step("review a", token=A), Step("review b", token=B)]
    assert active_tokens(scheme(), facts(), START, LIVE) == [A, B]


def test_one_branch_result_leaves_the_other_decision():
    assert go(START + [e("review a", "go", A)]) == [Step("review b", token=B)]


def test_the_join_passes_after_both():
    both = START + [e("review a", "go", A), e("review b", "go", B)]
    assert go(both) == [End("done")]
    assert active_tokens(scheme(), facts(), START, LIVE) == [A, B]


def test_a_question_in_one_branch_does_not_stop_the_other():
    journal = START + [e("review a", "failed", A)]
    assert go(journal) == [Ask("review a", {}, token=A), Step("review b", token=B)]


def test_an_end_inside_a_branch_ends_the_run():
    s = parse("task", {
        "start": "start",
        "nodes": {
            "start": {"kind": "action", "do": "take", "passes": ["ok"], "next": "fork"},
            "fork": {"kind": "fork"},
            "review a": {"kind": "role", "role": "reviewer", "next": "stop a"},
            "stop a": {"kind": "end", "reason": "a ended"},
            "review b": {"kind": "role", "role": "reviewer", "next": "join"},
            "join": {"kind": "join", "join": {"of": "fork"}},
        },
        "edges": {"a": {"from": "fork", "to": "review a"}, "b": {"from": "fork", "to": "review b"}},
        "interrupts": {},
    })
    assert decide(s, facts(), START + [e("review a", "go", A)], LIVE) == [End("a ended")]


def test_stop_ends_all():
    assert go(START + [e("review a", "go", A), {"step": "review b", "action": "stop"}]) == [End("stopped by the owner")]


def test_retry_cuts_only_the_token_that_owns_the_node():
    journal = START + [e("review a", "failed", A), e("review b", "go", B), {"step": "review a", "action": "retry"}]
    assert go(journal) == [Step("review a", token=A)]
    r = replay(scheme(), journal, LIVE)
    assert r.view(A).visits("review a") == 0
    assert r.view(B).visits("review b") == 1
    assert [v.node for v in r.view(B).path] == ["start", "review b"]


def test_a_waiting_token_at_the_join_yields_no_decision():
    assert go(START + [e("review b", "go", B)]) == [Step("review a", token=A)]
