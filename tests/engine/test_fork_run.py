"""The `fork` fixture (tests/schemes/fork.toml) run as `run.step` and the daemon run it: two reviewers of one role at once, the join, a question
in each branch, an `end` in a branch.

The outside is the fakes of test_run.py (a fake agent that records its starts) and the daemon of test_daemon.py; the journal is a real one.
"""
import copy
import tomllib
from pathlib import Path

import pytest

from singlepane.engine import inbox, run
from singlepane.engine.agent import RUNNING
from singlepane.engine.decisions import Ask, End
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_check import check
from singlepane.engine.scheme_flow import SchemeFlow
from tests.engine.test_daemon import Machine, machine, poll_again  # noqa: F401  (fixture)
from tests.engine.test_run import NUMBER, REPOSITORY, TASK, build, journal

TABLE = tomllib.loads((Path(__file__).parents[1] / "schemes" / "fork.toml").read_text())
A, B = "fork/a", "fork/b"
GO = {"reviewer": [("go", {}), ("go", {})]}


class Live:
    """What the scheme check reads of the settings: the one role and its verdicts."""

    def passes(self, role): return frozenset()
    def rounds(self, role): return None
    def setting(self, key): return None
    def setting_known(self, key): return False
    def verdicts(self, role): return ("go", "no_go") if role == "reviewer" else ()
    def writes_code(self, role): return False


def scheme(table=TABLE):
    return parse("task", copy.deepcopy(table))


def make(tmp_path, script=GO, running=99, table=TABLE):
    """An engine over the fork scheme; the agents run until the test lets them end (`running`)."""
    return build(tmp_path, script, running=running, workflow=SchemeFlow(scheme(table), None, False))


def entries_of(tmp_path):
    return journal(tmp_path).read()


def both_started(tmp_path, **options):
    world, agent, engine = make(tmp_path, **options)
    run.step(engine, TASK)
    run.step(engine, TASK)
    return world, agent, engine


def finish(agent, index):
    """The agent that was started `index`th ends."""
    agent.waiting[agent.started[index]["handle"]] = 0


def qids(tmp_path):
    return inbox.qids_of(f"{REPOSITORY}#{NUMBER}", entries_of(tmp_path))


def decisions(tmp_path, engine):
    entries = entries_of(tmp_path)
    return run.flow_of(engine, TASK, entries).decisions(run.read(engine, TASK, entries), entries)


def test_the_fork_fixture_passes_scheme_check():
    problems = check(scheme(), Live())
    assert [p for p in problems if p.level == "error"] == []


def test_two_agent_processes_of_one_reference_run_at_once(tmp_path):
    world, agent, engine = both_started(tmp_path)
    handles = [s["handle"] for s in agent.started]
    assert [s["role"] for s in agent.started] == ["reviewer", "reviewer"] and len(set(handles)) == 2
    assert [agent.poll(h) for h in handles] == [RUNNING, RUNNING]
    assert sorted(token for _node, token in run.unfinished(entries_of(tmp_path))) == [A, B]


def test_the_journal_holds_two_started_records_with_different_step_and_token_and_the_same_role(tmp_path):
    both_started(tmp_path)
    started = [e for e in entries_of(tmp_path) if "started" in e and "handle" in e]       # the entry before the start has no handle yet
    assert sorted((e["started"], e["token"]) for e in started) == [("review a", A), ("review b", B)]
    assert len({e["handle"] for e in started}) == 2
    assert {e["role"] for e in started} == {"reviewer"}


def until(engine, kind, limit=8):
    for _ in range(limit):
        outcome = run.step(engine, TASK)
        if isinstance(outcome.decision, kind):
            return outcome
    raise AssertionError(f"no {kind.__name__} in {limit} steps")


def test_the_join_passes_after_both(tmp_path):
    world, agent, engine = both_started(tmp_path)
    finish(agent, 0)
    run.step(engine, TASK)
    assert [e["step"] for e in entries_of(tmp_path) if "step" in e] == ["review a"]
    assert not any(isinstance(d, End) for d in decisions(tmp_path, engine))        # the join waits for branch b
    finish(agent, 1)
    until(engine, Ask)                                  # branch b asks the owner before it reaches the join
    inbox.answer_qid(engine, qids(tmp_path)[0], "yes")
    assert not any("ended" in e for e in entries_of(tmp_path))
    assert until(engine, End).decision == End("done")


def queued(machine, parallel, table=TABLE):
    """The daemon runs task 7 as the real fork over the fakes of test_run.py; task 2, added once the fork runs, is a plain task of the machine's script."""
    machine.set(f'[queue]\nparallel = {parallel}\n[daemon]\nsafety_interval = 100000000\n')
    world, agent, engine = make(machine.root, table=table)
    engine.tracker = machine.tracker
    machine.tracker.add(NUMBER)
    machine.connect = lambda loaded, repository: engine
    machine.by_ref = lambda found, ref: run.step(engine, ref) if ref.id == str(NUMBER) else machine.script(found, int(ref.id))
    return agent, machine.daemon()


def test_queue_parallel_counts_both(machine):
    agent, found = queued(machine, 2)
    found.tick()
    assert [s["role"] for s in agent.started] == ["reviewer", "reviewer"]
    assert found.flying == {f"{REPOSITORY}#{NUMBER}": 2}
    machine.tracker.add(2)
    poll_again(machine, found)
    assert 2 not in machine.calls                           # parallel 2: both slots are the fork's


def test_queue_parallel_three_lets_another_reference_start(machine):
    agent, found = queued(machine, 3)
    found.tick()
    assert len(agent.started) == 2
    machine.tracker.add(2)
    poll_again(machine, found)
    assert 2 in machine.calls                               # parallel 3: one slot is left


def both_ask():
    """The fixture with a question in branch a too: `review a` goes through `ask a` to the join."""
    table = copy.deepcopy(TABLE)
    table["nodes"]["ask a"] = {"kind": "ask", "text": "The first review is done. Go on?", "options": ["yes", "no"]}
    table["edges"]["review a: done"]["to"] = "ask a"
    table["edges"]["ask a: done"] = {"from": "ask a", "to": "join"}
    return table


def asking(tmp_path):
    """Both branches are reviewed and have asked the owner."""
    world, agent, engine = make(tmp_path, table=both_ask())
    run.step(engine, TASK)
    run.step(engine, TASK)
    finish(agent, 0)
    finish(agent, 1)
    for _ in range(4):
        run.step(engine, TASK)
    return engine


@pytest.mark.parametrize("first, second", [(0, 1), (1, 0)], ids=["a then b", "b then a"])
def test_a_question_from_each_branch_is_its_own_inbox_item_answered_in_any_order(tmp_path, first, second):
    engine = asking(tmp_path)
    items = inbox.listing(engine.state, lambda repository: engine)
    assert [(i.step, i.branch) for i in items] == [("ask a", A), ("owner yes", B)]
    open_qids, tokens = qids(tmp_path), [A, B]
    assert open_qids[0] != open_qids[1]
    inbox.answer_qid(engine, open_qids[first], "yes")
    assert [e["token"] for e in inbox.open_asks(entries_of(tmp_path))] == [tokens[second]]
    assert not any(isinstance(d, End) for d in decisions(tmp_path, engine))       # the join waits for the other branch
    inbox.answer_qid(engine, open_qids[second], "yes")
    assert inbox.open_asks(entries_of(tmp_path)) == []
    assert until(engine, End).decision == End("done")


def ending_a():
    """The fixture with an `end` in branch a: `review a` goes to `stop a` (the scheme check refuses it; the interpreter ends the run: test_interpret_tokens.py)."""
    table = copy.deepcopy(TABLE)
    table["nodes"]["stop a"] = {"kind": "end", "reason": "a ended"}
    table["edges"]["review a: done"]["to"] = "stop a"
    return table


def test_an_end_in_a_branch_stops_the_other_branchs_agent_as_an_owner_stop_does(machine):
    agent, found = queued(machine, 2, table=ending_a())
    found.tick()
    handles = [s["handle"] for s in agent.started]
    assert len(handles) == 2
    agent.waiting[handles[0]] = 0                           # branch a's agent ends: its result leads to the `end`
    for _ in range(4):
        poll_again(machine, found)
    entries = machine.journal(NUMBER).read()
    stopping = next(e for e in entries if "stopping" in e)
    assert stopping["stopping"] == [{"step": "review b", "handle": handles[1]}]       # the shape of the owner's `stopping` entry
    assert agent.stopped == [(handles[1], False)]           # the agent of branch b went through the stop path: the daemon signalled it
    kinds = [next(k for k in ("stopping", "action", "ended") if k in e) for e in entries if {"stopping", "action", "ended"} & e.keys()]
    assert kinds == ["stopping", "action", "ended"]         # the stop is written once the process is gone, and only then the round ends
    assert next(e for e in entries if e.get("action") == "stop")["aborted"] == ["review b"]
