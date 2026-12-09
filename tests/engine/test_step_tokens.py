"""Unfinished starts by (node, token), `run.recover` over every one of them, `run.step` with several decisions (singlepane/engine/run.py)."""
from singlepane.engine import run
from singlepane.engine.agent import FINISHED
from singlepane.engine.decisions import Ask, Step, Wait
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_flow import SchemeFlow
from tests.engine.test_run import TASK, build, journal as task_journal

A, B = "fork/a", "fork/b"


def scheme():
    return parse("task", {
        "start": "fork",
        "nodes": {
            "fork": {"kind": "fork"},
            "review a": {"kind": "role", "role": "reviewer", "passes": ["go"], "next": "join"},
            "review b": {"kind": "role", "role": "reviewer", "passes": ["go"], "next": "join"},
            "join": {"kind": "join", "join": {"of": "fork"}},
            "done": {"kind": "end", "reason": "done"},
        },
        "edges": {"a": {"from": "fork", "to": "review a"}, "b": {"from": "fork", "to": "review b"},
                  "after": {"from": "join", "to": "done"}},
        "interrupts": {},
    })


def started(node, token, handle, **more):
    return {"started": node, "token": token, "handle": handle, "head": "h", "branch": None, "source": "engine", "role": "reviewer", **more}


def make(tmp_path, script=None):
    return build(tmp_path, script or {}, workflow=SchemeFlow(scheme(), None, False))


def test_unfinished_is_keyed_by_node_and_token():
    entries = [started("review a", A, "h1"), started("review b", B, "h2")]
    assert list(run.unfinished(entries)) == [("review a", A), ("review b", B)]
    popped = entries + [{"step": "review a", "result": "go", "token": A}]
    assert list(run.unfinished(popped)) == [("review b", B)]
    assert list(run.unfinished(entries + [{"aborted": "review b", "token": B}])) == [("review a", A)]
    assert list(run.unfinished(entries + [{"step": "review b", "result": "go"}])) == [("review a", A), ("review b", B)]   # another token: not this start
    assert list(run.unfinished(entries + [{"action": "stop", "aborted": ["review a", "review b"]}])) == []


def test_recover_skips_a_running_agent_and_settles_the_other(tmp_path):
    world, agent, engine = make(tmp_path, {"reviewer": [("go", {}), ("go", {})]})
    for handle in ("ha", "hb"):
        agent.start("reviewer", "m", str(tmp_path), "p", handle=handle)
    agent.waiting["ha"] = 9           # A still runs, B has finished
    agent.waiting["hb"] = 0
    log = task_journal(tmp_path)
    log.append({"scheme": run.pin.pin_record(scheme())})
    log.append(started("review a", A, "ha"))
    log.append(started("review b", B, "hb"))
    ctx = ctx_of(engine, log)
    found = run.recover(ctx)
    assert found.settled is not None and found.settled.result == "go"
    assert isinstance(found.pending, run.Pending)
    done = [e for e in log.read() if e.get("step")]
    assert [(e["step"], e["token"]) for e in done] == [("review b", B)]
    assert list(run.unfinished(log.read())) == [("review a", A)]


def ctx_of(engine, log):
    entries = log.read()
    flow = run.flow_of(engine, TASK, entries)
    return run.Ctx(engine, TASK, log, entries, run.read(engine, TASK, entries), flow)


def test_step_launches_one_branch_and_reports_more(tmp_path):
    world, agent, engine = make(tmp_path, {"reviewer": [("go", {}), ("go", {})]})
    out = run.step(engine, TASK)
    assert out.decision.name == "review a" and out.more is True and out.tokens == 2
    starts = [e for e in task_journal(tmp_path).read() if "started" in e]
    assert {(e["started"], e["token"]) for e in starts} == {("review a", A)}
    settled = run.step(engine, TASK)    # a's agent has finished: a settled recovery ends the call
    assert settled.decision.name == "review a" and settled.result == "go"
    last = run.step(engine, TASK)
    assert last.decision.name == "review b" and last.more is False and last.tokens == 1


def test_step_with_all_branches_running_returns_a_wait_with_the_pending_note(tmp_path):
    world, agent, engine = make(tmp_path, {"reviewer": [("go", {}), ("go", {})]})
    agent.running = 99
    first = run.step(engine, TASK)
    second = run.step(engine, TASK)
    assert first.decision.name == "review a" and first.more is True
    assert second.decision.name == "review b" and second.more is False
    third = run.step(engine, TASK)
    assert isinstance(third.decision, Wait) and third.result is None and third.note
    assert list(run.unfinished(task_journal(tmp_path).read())) == [("review a", A), ("review b", B)]


def test_a_question_in_one_branch_is_recorded_with_its_token_and_the_other_branch_still_launches(tmp_path):
    world, agent, engine = make(tmp_path, {"reviewer": [("go", {})]})
    log = task_journal(tmp_path)
    log.append({"scheme": run.pin.pin_record(scheme())})
    log.append({"step": "review a", "result": "failed", "token": A, "head": "h", "source": "engine"})
    out = run.step(engine, TASK)
    assert out.decision.name == "review b"
    asked = [e for e in task_journal(tmp_path).read() if "asked" in e]
    assert [(e["asked"], e["token"]) for e in asked] == [("review a", A)]
    run.step(engine, TASK)              # b is settled; a's question is not recorded again
    assert len([e for e in task_journal(tmp_path).read() if "asked" in e]) == 1
    run.step(engine, TASK)              # b's step came after a's question: it is another token's, a's still stands
    entries = task_journal(tmp_path).read()
    assert ("review b", "go") in [(e.get("step"), e.get("result")) for e in entries]
    assert [(e["asked"], e["token"]) for e in entries if "asked" in e] == [("review a", A)]
