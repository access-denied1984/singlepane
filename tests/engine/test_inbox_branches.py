"""Questions of the branches of a fork in the inbox: one entry per open ask, each answered by its qid (inbox.py).

The outside is the fakes of test_run.py; the journal is a real one in a temporary folder.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, api_json, daemon, inbox, notify, report, run
from singlepane.engine.decisions import Ask, Step, Wait
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_flow import SchemeFlow
from tests.engine.test_daemon import Inline
from tests.engine.test_notify import SET_UP, Recorder, load
from tests.engine.test_run import NUMBER, REPOSITORY, SCRIPT, TASK, build, journal

A, B = "fork/a", "fork/b"
REF = f"{REPOSITORY}#{NUMBER}"


def scheme():
    return parse("task", {
        "start": "fork",
        "nodes": {
            "fork": {"kind": "fork"},
            "ask a": {"kind": "ask", "options": ["yes", "no"]},
            "ask b": {"kind": "ask", "options": ["yes", "no"]},
            "join": {"kind": "join", "join": {"of": "fork"}},
            "done": {"kind": "end", "reason": "done"},
        },
        "edges": {"a": {"from": "fork", "to": "ask a"}, "b": {"from": "fork", "to": "ask b"},
                  "a done": {"from": "ask a", "to": "join"}, "b done": {"from": "ask b", "to": "join"},
                  "after": {"from": "join", "to": "done"}},
        "interrupts": {},
    })


def make(tmp_path):
    return build(tmp_path, {}, workflow=SchemeFlow(scheme(), None, False))


def asking(tmp_path):
    """Both branches have asked."""
    world, agent, engine = make(tmp_path)
    run.step(engine, TASK)
    assert [e["token"] for e in journal(tmp_path).read() if "asked" in e] == [A, B]
    return engine


def entries_of(tmp_path):
    return journal(tmp_path).read()


def qids(tmp_path):
    return inbox.qids_of(REF, entries_of(tmp_path))


def listed(engine):
    return inbox.listing(engine.state, lambda repository: engine)


def decisions(tmp_path, engine):
    entries = entries_of(tmp_path)
    return run.flow_of(engine, TASK, entries).decisions(run.read(engine, TASK, entries), entries)


def test_two_open_asks_in_two_branches_are_two_items_labelled_with_their_branch(tmp_path):
    engine = asking(tmp_path)
    assert [e["asked"] for e in inbox.open_asks(entries_of(tmp_path))] == ["ask a", "ask b"]
    assert [(i.step, i.branch) for i in listed(engine)] == [("ask a", A), ("ask b", B)]
    entries = entries_of(tmp_path)
    assert [int(q.rpartition("@")[2]) for q in qids(tmp_path)] == [i for i, e in enumerate(entries) if "asked" in e]
    text = "\n".join(inbox.render(listed(engine)))
    assert f"branch: {A}" in text and f"branch: {B}" in text
    assert all(qid in text for qid in qids(tmp_path))
    assert "engine answer" not in text          # by reference it would be refused


@pytest.mark.parametrize("first, second", [(0, 1), (1, 0)], ids=["a then b", "b then a"])
def test_they_are_answered_in_any_order_and_only_their_branch_goes_on(tmp_path, first, second):
    engine = asking(tmp_path)
    open_qids, tokens, nodes = qids(tmp_path), [A, B], ["ask a", "ask b"]
    inbox.answer_qid(engine, open_qids[first], "yes")
    answered = entries_of(tmp_path)[-1]
    assert (answered["step"], answered["result"], answered["token"]) == (nodes[first], "yes", tokens[first])
    assert qids(tmp_path) == [open_qids[second]]
    assert [(i.step, i.branch) for i in listed(engine)] == [(nodes[second], tokens[second])]
    assert [(d.step, d.token) for d in decisions(tmp_path, engine) if isinstance(d, Ask)] == [(nodes[second], tokens[second])]
    inbox.answer_qid(engine, open_qids[second], "no")
    assert qids(tmp_path) == [] and listed(engine) == []


def test_an_answer_names_its_question_by_qid(tmp_path):
    engine = asking(tmp_path)
    first, second = qids(tmp_path)
    with pytest.raises(inbox.AnswerError) as several:
        inbox.answer(engine, TASK, "yes")
    assert str(several.value) == f"several questions are open: {first}, {second}"
    inbox.answer_qid(engine, first, "yes")
    with pytest.raises(inbox.AnswerError, match="already answered"):
        inbox.answer_qid(engine, first, "yes")
    inbox.answer(engine, TASK, "yes")           # one left: the reference names it
    assert qids(tmp_path) == []


def test_the_cli_with_a_daemon_refuses_a_reference_with_several_questions(tmp_path, monkeypatch, capsys):
    engine = asking(tmp_path)
    monkeypatch.setattr(cli, "engine_of", lambda args: (engine, TASK))
    monkeypatch.setattr(daemon, "running", lambda state: True)
    before = entries_of(tmp_path)
    assert cli.run(["engine", "answer", REF, "yes"]) == 2
    assert f"several questions are open: {', '.join(qids(tmp_path))}" in capsys.readouterr().err
    assert entries_of(tmp_path) == before


def test_stop_closes_both(tmp_path):
    engine = asking(tmp_path)
    inbox.answer_qid(engine, qids(tmp_path)[0], "stop")
    assert "token" not in entries_of(tmp_path)[-1]
    assert inbox.open_asks(entries_of(tmp_path)) == [] and listed(engine) == []


def test_the_stop_of_a_running_task_closes_both(tmp_path):
    engine = asking(tmp_path)
    inbox.stop_task(engine, TASK)
    assert inbox.open_asks(entries_of(tmp_path)) == []


def test_the_end_of_the_round_closes_the_questions_of_its_branches():
    asked = [{"asked": "ask a", "token": A}, {"asked": "ask b", "token": B}]
    assert inbox.open_asks(asked + [{"ended": "task closed"}]) == []


def guarded(tmp_path):
    """The guard holds branch a; branch b asks its own question."""
    world, agent, engine = make(tmp_path)
    log = journal(tmp_path)
    log.append({"scheme": run.pin.pin_record(scheme())})
    log.append({"aborted": "ask a", "reason": "a word", "token": A, "source": "engine"})
    log.append({"asked": "ask a: forbidden", "options": {}, "head": "h", "reason": "a word", "token": A, "source": "guard"})
    log.append({"asked": "ask b", "options": ["yes", "no"], "head": "h", "token": B, "source": "engine"})
    return engine


def test_a_retry_in_one_branch_closes_and_releases_only_that_branch(tmp_path):
    engine = guarded(tmp_path)
    first, second = qids(tmp_path)
    inbox.answer_qid(engine, first, "retry")
    assert "token" not in entries_of(tmp_path)[-1]
    assert qids(tmp_path) == [second]
    found = {d.token: d for d in decisions(tmp_path, engine)}
    assert found[A] == Ask("ask a", {"yes": "", "no": ""}, token=A)        # no longer the guard's hold: the node again
    assert found[B].step == "ask b"


def test_a_retry_of_a_branch_does_not_release_a_hold_of_the_main_token(tmp_path):
    engine = guarded(tmp_path)
    journal(tmp_path).append({"asked": "ask b: gave up", "options": {}, "head": "h", "source": "daemon"})
    inbox.answer_qid(engine, qids(tmp_path)[0], "retry")
    assert [e["asked"] for e in inbox.open_asks(entries_of(tmp_path))] == ["ask b", "ask b: gave up"]
    assert decisions(tmp_path, engine) == [Ask("ask b: gave up", {})]


def test_an_item_shows_the_output_of_its_own_branch(tmp_path):
    world, agent, engine = make(tmp_path)
    log = journal(tmp_path)
    for token, node in ((A, "ask a"), (B, "ask b")):
        log.append({"step": "reviewer", "result": f"from {token}", "token": token, "source": "role"})
        log.append({"asked": node, "options": ["yes"], "head": "h", "token": token, "source": "engine"})
    assert [i.output for i in listed(engine)] == [f"reviewer: from {A}", f"reviewer: from {B}"]


def test_with_one_token_open_ask_and_qid_equal_the_old_ones():
    ask = {"asked": "x"}
    for entries in ([], [ask], [ask, {"waiting": "x"}], [ask, {"step": "x"}], [ask, {"started": "x"}], [{"asked": "w"}, ask]):
        old = inbox.open_ask(entries)
        assert inbox.open_asks(entries) == ([old] if old else [])
        assert inbox.qids_of(REF, entries) == ([inbox.qid_of(REF, entries)] if old else [])


def test_the_api_item_carries_branch_or_null(tmp_path):
    engine = asking(tmp_path)
    found = api_json.items(engine.state, lambda repository: engine)
    assert [(i["qid"], i["branch"]) for i in found] == list(zip(qids(tmp_path), [A, B]))
    plain = tmp_path / "plain"
    journal(plain).append({"asked": "ask a", "options": ["yes"], "head": "h", "source": "engine"})
    assert [i["branch"] for i in api_json.items(plain / "state", lambda repository: engine)] == [None]


def test_notify_sends_each_branch_question_once(tmp_path):
    engine = asking(tmp_path)
    loaded, notifier, sent = load(tmp_path, SET_UP), Recorder(), notify.Sent(engine.state)
    first, second = qids(tmp_path)
    still_open = lambda qid: daemon.Daemon.still_open(engine, qid)      # it reads only `.state`

    def deliver():
        items = api_json.items(engine.state, lambda repository: engine)
        notify.run(loaded, notifier, sent, items, datetime(2026, 12, 9, 12, 0), still_open=still_open)

    deliver()
    deliver()
    assert [qid for qid, _ in notifier.sends] == [first, second]
    assert notifier.closed == []
    inbox.answer_qid(engine, second, "yes")
    deliver()
    assert [qid for qid, _, _ in notifier.closed] == [second] and len(notifier.sends) == 2


def test_a_retry_of_a_branch_question_asks_it_again(tmp_path):
    engine = asking(tmp_path)
    first, second = qids(tmp_path)
    inbox.answer_qid(engine, first, "retry")
    assert qids(tmp_path) == [second]
    run.step(engine, TASK)
    assert [(e["asked"], e["token"]) for e in inbox.open_asks(entries_of(tmp_path))] == [("ask b", B), ("ask a", A)]


def test_the_cli_inbox_with_a_daemon_names_each_question_and_its_branch(tmp_path, monkeypatch, capsys):
    engine = asking(tmp_path)
    found = SimpleNamespace(state=engine.state, loaded=engine.loaded)
    monkeypatch.setattr(daemon, "Daemon", lambda config, log=None: found)
    monkeypatch.setattr(daemon, "running", lambda state: True)
    monkeypatch.setattr(api, "ask_local", lambda loaded, path: api_json.items(engine.state, lambda repository: engine))
    assert cli.run_engine_lists(SimpleNamespace(action="inbox", config=None)) == 0
    text = capsys.readouterr().out
    assert f"branch: {A}" in text and f"branch: {B}" in text
    assert all(qid in text for qid in qids(tmp_path))
    assert "engine answer" not in text


def one_asks_one_runs(tmp_path, **top):
    """Branch a asks while the agent of branch b runs."""
    running_b = parse("task", {
        "start": "fork",
        "nodes": {"fork": {"kind": "fork"}, "ask a": {"kind": "ask", "options": ["yes", "no"]},
                  "reviewer": {"kind": "role", "role": "reviewer"},
                  "join": {"kind": "join", "join": {"of": "fork"}}, "done": {"kind": "end", "reason": "done"}},
        "edges": {"a": {"from": "fork", "to": "ask a"}, "b": {"from": "fork", "to": "reviewer"},
                  "a done": {"from": "ask a", "to": "join"}, "b done": {"from": "reviewer", "to": "join"},
                  "after": {"from": "join", "to": "done"}},
        "interrupts": {}, **top,
    })
    world, agent, engine = build(tmp_path, {"reviewer": [("go", {})]}, running=99, workflow=SchemeFlow(running_b, None, False))
    run.step(engine, TASK)
    assert [token for _node, token in run.unfinished(entries_of(tmp_path))] == [B]
    assert [e["token"] for e in inbox.open_asks(entries_of(tmp_path))] == [A]
    return agent, engine


def test_stop_on_one_branchs_question_stops_the_agent_of_the_other(tmp_path):
    agent, engine = one_asks_one_runs(tmp_path)
    handle = agent.started[-1]["handle"]
    inbox.answer_qid(engine, qids(tmp_path)[0], "stop")
    last = entries_of(tmp_path)[-1]
    assert (last["stopping"], last["source"]) == ([{"step": "reviewer", "handle": handle}], "owner")
    assert inbox.open_asks(entries_of(tmp_path)) == [] and listed(engine) == []
    assert run.step(engine, TASK).decision == Wait("stopping")
    assert not any("ended" in e for e in entries_of(tmp_path))


def role_asked(tmp_path, data):
    """Branch a's role asked the owner; branch b asks its own question."""
    world, agent, engine = make(tmp_path)
    log = journal(tmp_path)
    log.append({"scheme": run.pin.pin_record(scheme())})
    log.append({"step": "ask a", "role": "worker", "result": "ask_owner", "data": data, "token": A, "source": "role"})
    log.append({"asked": "ask a", "options": {}, "head": "h", "token": A, "source": "engine"})
    log.append({"asked": "ask b", "options": ["yes", "no"], "head": "h", "token": B, "source": "engine"})
    return engine


@pytest.mark.parametrize("data, choose", [
    ({"question": "Who runs it?", "options": [{"id": "a", "label": "You run it"}]}, lambda engine, qid: inbox.record_choice(engine, qid, "a", None)),
    ({"options": [{"id": "a", "label": "You run it"}]}, lambda engine, qid: inbox.record_custom(engine, qid, "c:0")),
], ids=["choice", "custom"])
def test_a_choice_or_a_button_answers_the_branch_question_it_names(tmp_path, data, choose):
    engine = role_asked(tmp_path, data)
    first, second = qids(tmp_path)
    choose(engine, first)       # not the latest open one
    answered = entries_of(tmp_path)[-1]
    assert (answered["step"], answered["action"], answered["of"]) == ("ask a", "retry", A)
    assert "token" not in answered
    assert qids(tmp_path) == [second]


def test_a_retry_of_another_branch_is_not_an_items_last_output(tmp_path):
    world, agent, engine = make(tmp_path)
    log = journal(tmp_path)
    log.append({"step": "reviewer", "result": "from a", "token": A, "source": "role"})
    log.append({"asked": "ask a", "options": ["yes"], "head": "h", "token": A, "source": "engine"})
    log.append({"step": "reviewer", "result": "retry", "action": "retry", "of": B, "source": "owner"})
    assert [i.output for i in listed(engine)] == ["reviewer: from a"]


def test_the_report_counts_each_branch_answer_against_its_own_question():
    at = lambda minute, **entry: {**entry, "at": f"2026-12-09T12:{minute:02}:00+00:00"}
    first = at(10, step="ask a", result="yes", token=A, source="owner")
    second = at(30, step="ask b", result="no", token=B, source="owner")
    entries = [at(0, asked="ask a", token=A), at(5, asked="ask b", token=B), first, second]
    assert report.answers(entries, timezone.utc) == [(first, 10), (second, 25)]


def daemon_of(tmp_path, monkeypatch, engine):
    """A daemon over `engine`, stepping for real, with the task in its queue."""
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    engine.tracker.queue_candidates = lambda: [engine.tracker.task(NUMBER)]
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(
        f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:acme/demo"\n')
    return daemon.Daemon(tmp_path / "machine.toml", state=engine.state, connect=lambda loaded, repository: engine,
                         pool=Inline(), log=lambda text: None)


def assert_the_round_ends_and_cleans_up(tmp_path, found, world):
    for _ in range(3):
        found.finish_stops()
        found.tick()
    entries = entries_of(tmp_path)
    assert inbox.open_ask(entries) is None and not daemon.gave_up(entries)
    assert any("ended" in e for e in entries)
    assert world.cleanups == 1


def test_stop_of_a_task_with_a_held_question_ends_the_round_and_cleans_up(tmp_path, monkeypatch):
    world, agent, engine = build(tmp_path, SCRIPT)
    for _ in range(3):
        run.step(engine, TASK)                  # taken, branched, base merged: a round with nothing running
    journal(tmp_path).append({"asked": "worker: gave up", "options": {}, "head": "h", "source": "daemon"})
    found = daemon_of(tmp_path, monkeypatch, engine)
    found.tick()
    assert agent.started == []                  # held
    inbox.stop_task(engine, TASK)
    assert_the_round_ends_and_cleans_up(tmp_path, found, world)


@pytest.mark.parametrize("stop", [
    lambda engine, qid: inbox.answer_qid(engine, qid, "stop"),
    lambda engine, qid: inbox.stop_task(engine, TASK),
], ids=["answer", "stop task"])
def test_stop_with_a_held_question_and_a_running_agent_ends_the_round_and_cleans_up(tmp_path, monkeypatch, stop):
    agent, engine = one_asks_one_runs(tmp_path, on_end="cleanup")
    journal(tmp_path).append({"asked": "ask a: gave up", "options": {}, "head": "h", "token": A, "source": "daemon"})
    agent.stop = lambda handle, force=False: "gone"
    agent.scrub = lambda handle, hidden=None: True
    found = daemon_of(tmp_path, monkeypatch, engine)
    stop(engine, qids(tmp_path)[0])
    assert run.stopping_of(entries_of(tmp_path)) is not None
    assert_the_round_ends_and_cleans_up(tmp_path, found, engine.git.w)
