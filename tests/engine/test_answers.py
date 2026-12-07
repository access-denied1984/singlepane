"""Answers through one serialized path: `inbox.answer_qid` (C5), `engine answer`, `POST /api/answer`.

The outside is the fakes of test_run.py (a real journal in a temporary folder); the daemon is the Machine of test_daemon.py.
"""
import importlib.util
import json
import multiprocessing
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, daemon, inbox, run
from singlepane.engine.journal import Journal


def load(name, file):
    """A sibling test module by path: tests/engine is no package."""
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


fakes = load("engine_test_run_fakes", "test_run.py")
dfakes = load("engine_test_daemon_fakes", "test_daemon.py")
NUMBER, REPOSITORY, build, drive, engine_step, journal = fakes.NUMBER, fakes.REPOSITORY, fakes.build, fakes.drive, fakes.engine_step, fakes.journal
REF = f"{REPOSITORY}#{NUMBER}"


def at_merge_question(tmp_path):
    world, agent, engine = build(tmp_path, fakes.SCRIPT)
    drive(engine, 15)
    engine_step(engine)
    asked = inbox.open_ask(journal(tmp_path).read())
    assert asked["asked"] == "owner yes on merge"
    return world, engine


def open_qid(tmp_path):
    return inbox.qid_of(REF, journal(tmp_path).read())


def test_answer_wakes_the_daemon(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = dfakes.Machine(tmp_path, "[queue]\nparallel = 1\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()
    machine.journal(1).append({"asked": "owner yes on merge", "options": {}, "head": "h1", "source": "engine"})
    ref = f"{dfakes.REPOSITORY}#1"
    engine = machine.connect(found.loaded, dfakes.REPOSITORY)
    parked = len(machine.calls)
    inbox.answer_qid(engine, inbox.qid_of(ref, machine.journal(1).read()), "yes", None)
    assert daemon.wakes(machine.state) == [ref]
    found.tick()
    assert len(machine.calls) == parked + 1 and machine.calls[-1] == 1


def test_cli_answer_without_daemon_runs_a_step(tmp_path, monkeypatch, capsys):
    world, engine = at_merge_question(tmp_path)
    monkeypatch.setattr(cli, "engine_of", lambda args: (engine, fakes.TASK))
    assert not daemon.running(engine.state)
    code = cli.run(["engine", "answer", REF, "yes"])
    assert code == 0 and "step merge" in capsys.readouterr().out and world.merged
    assert [e["result"] for e in journal(tmp_path).read() if e.get("source") == "owner"] == ["yes"]


def race(engine, qid, option):
    out = multiprocessing.get_context("fork").Queue()

    def child():
        try:
            inbox.answer_qid(engine, qid, option, None)
            out.put("ok")
        except inbox.AnswerError as error:
            out.put(str(error))
    processes = [multiprocessing.get_context("fork").Process(target=child) for _ in range(2)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(20)
    return sorted(out.get(timeout=5) for _ in processes)


def test_two_concurrent_answers_one_wins(tmp_path):
    world, engine = at_merge_question(tmp_path)
    assert race(engine, open_qid(tmp_path), "yes") == ["already answered", "ok"]
    assert len([e for e in journal(tmp_path).read() if e.get("source") == "owner"]) == 1


def test_old_qid_after_new_question_refused(tmp_path):
    world, engine = at_merge_question(tmp_path)
    old = open_qid(tmp_path)
    journal(tmp_path).append({"asked": "owner yes on merge", "options": {}, "head": "newer", "source": "engine"})
    with pytest.raises(inbox.AnswerError, match="already answered"):
        inbox.answer_qid(engine, old, "yes", None)
    assert not any(e.get("source") == "owner" for e in journal(tmp_path).read())
    inbox.answer_qid(engine, open_qid(tmp_path), "yes", None)


def test_an_answer_for_another_head_or_commit_than_the_question_recorded_is_stale(tmp_path):
    world, engine = at_merge_question(tmp_path)
    qid = open_qid(tmp_path)
    asked = inbox.open_ask(journal(tmp_path).read())
    assert asked["head"] == world.remote[world.branch] and asked["commit"] == world.local
    world.local = "c-other"                              # a commit by hand in the worktree
    with pytest.raises(inbox.AnswerError, match="stale: commit changed"):
        inbox.answer_qid(engine, qid, "yes", None)
    world.local = asked["commit"]
    world.remote[world.branch] = "someone-pushed"
    with pytest.raises(inbox.AnswerError, match="stale: head changed"):
        inbox.answer_qid(engine, qid, "yes", None)
    assert not any(e.get("source") == "owner" for e in journal(tmp_path).read())
    world.remote[world.branch] = asked["head"]
    inbox.answer_qid(engine, qid, "yes", None)
    owner = [e for e in journal(tmp_path).read() if e.get("source") == "owner"][0]
    assert owner["commit"] == asked["commit"]            # the answer counts for that commit only


def test_the_stale_answer_is_a_409_on_the_wire(tmp_path):
    world, engine = at_merge_question(tmp_path)
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=engine.state))
    world.local = "c-other"
    status, body = api.ROUTES[("POST", "/api/answer")](server, {}, {}, json.dumps({"qid": open_qid(tmp_path), "option": "yes"}).encode())
    assert (status, body) == (409, {"error": "stale: commit changed"})


def test_a_started_entry_after_an_asked_closes_the_question(tmp_path):
    entries = [{"asked": "x", "options": {}}, {"started": "x"}]
    assert inbox.open_ask(entries) is None and inbox.qid_of(REF, entries) is None


def test_step_asking_while_answer_waits(tmp_path):
    world, engine = at_merge_question(tmp_path)
    journal(tmp_path).append({"asked": "owner yes on merge", "options": {}, "head": "stale", "source": "engine"})
    old = open_qid(tmp_path)
    inside, release, task = threading.Event(), threading.Event(), engine.tracker.task

    def slow(number):               # called by run.step under the task's lock
        inside.set()
        release.wait(10)
        return task(number)
    engine.tracker.task = slow
    stepping = threading.Thread(target=engine_step, args=(engine,))
    stepping.start()
    assert inside.wait(10)
    errors = []

    def answering():
        try:
            inbox.answer_qid(engine, old, "yes", None)
        except inbox.AnswerError as error:
            errors.append(str(error))
    waiting = threading.Thread(target=answering)
    waiting.start()
    waiting.join(0.3)
    assert waiting.is_alive()       # it waits for the step's lock
    release.set()
    stepping.join(10)
    waiting.join(10)
    assert errors == ["already answered"]
    assert open_qid(tmp_path) != old and not any(e.get("source") == "owner" for e in journal(tmp_path).read())


def failed_machine(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = dfakes.Machine(tmp_path, "[daemon]\nfailures = 3\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    entries = [{"asked": "owner yes on merge", "options": {}, "head": "h1", "source": "engine"}]
    entries += [{"aborted": "merge", "reason": "the head moved", "source": "engine"}] * 3
    for entry in entries:
        machine.journal(1).append(entry)
    ref = f"{dfakes.REPOSITORY}#1"
    return machine, found, machine.connect(found.loaded, dfakes.REPOSITORY), ref


def test_daemon_fail_ask_races_old_answer(tmp_path, monkeypatch):
    machine, found, engine, ref = failed_machine(tmp_path, monkeypatch)
    old = inbox.qid_of(ref, machine.journal(1).read())
    journal_ = machine.journal(1)
    errors = []
    with inbox.step_lock(journal_, 1):          # a step holds the lock
        answering = threading.Thread(target=lambda: errors.append(_answer(engine, old)))
        failing = threading.Thread(target=found.fail, args=(ref, "merge", "the head moved"))
        answering.start()
        failing.start()
        answering.join(0.3)
        assert answering.is_alive()
        # the step ends by writing nothing: release below lets whichever comes first go on
    answering.join(10)
    failing.join(10)
    entries = journal_.read()
    gave_up = [e for e in entries if e.get("asked") == "merge: gave up"]
    owner = [e for e in entries if e.get("source") == "owner"]
    assert len(gave_up) + len(owner) == 1, entries       # exactly one of them wins the lock; the other sees it
    if gave_up:
        assert errors == ["already answered"]


def _answer(engine, qid):
    try:
        inbox.answer_qid(engine, qid, "stop", None)
        return "ok"
    except inbox.AnswerError as error:
        return str(error)


def test_daemon_fail_after_answer_writes_nothing(tmp_path, monkeypatch):
    machine, found, engine, ref = failed_machine(tmp_path, monkeypatch)
    inbox.answer_qid(engine, inbox.qid_of(ref, machine.journal(1).read()), "stop", None)
    before = machine.journal(1).read()
    found.fail(ref, "merge", "the head moved")
    assert machine.journal(1).read() == before


def test_daemon_fail_asks_when_no_answer_came(tmp_path, monkeypatch):
    machine, found, engine, ref = failed_machine(tmp_path, monkeypatch)
    old = inbox.qid_of(ref, machine.journal(1).read())
    found.fail(ref, "merge", "the head moved")
    assert inbox.open_ask(machine.journal(1).read())["asked"] == "merge: gave up"
    with pytest.raises(inbox.AnswerError, match="already answered"):
        inbox.answer_qid(engine, old, "stop", None)


def test_bad_option_409_with_options(tmp_path):
    world, engine = at_merge_question(tmp_path)
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=engine.state))
    post = api.ROUTES[("POST", "/api/answer")]
    status, body = post(server, {}, {}, json.dumps({"qid": open_qid(tmp_path), "option": "bogus"}).encode())
    assert status == 409 and body["options"] == ["yes", "no", "stop", "retry"] and "bogus" in body["error"]
    assert post(server, {}, {}, b"nonsense")[0] == 400
    assert post(server, {}, {}, json.dumps({"qid": "nope#1@0", "option": "yes"}).encode())[0] == 404
    status, body = post(server, {}, {}, json.dumps({"qid": open_qid(tmp_path), "option": "yes"}).encode())
    assert (status, body) == (200, {"ok": True})
    status, body = post(server, {}, {}, json.dumps({"qid": f"{REF}@0", "option": "yes"}).encode())
    assert (status, body) == (409, {"error": "already answered"})


def test_answer_waits_at_most_answer_wait_then_busy(tmp_path):
    world, engine = at_merge_question(tmp_path)
    engine.loaded.values["inbox.answer_wait"] = (1, "machine")
    with inbox.step_lock(journal(tmp_path), 1):
        with pytest.raises(inbox.AnswerError, match="busy"):
            inbox.answer_qid(engine, open_qid(tmp_path), "yes", None)


# ---- choices (C3)

def at_worker_question(tmp_path):
    ask = {"question": "Who runs it?", "options": [{"id": "a", "label": "The worker runs it"}, {"id": "b", "label": "You run it"}]}
    world, agent, engine = build(tmp_path, {"worker": [("ask_owner", ask), ("done", {})], "reviewer": [("go", {})]})
    for _ in range(8):
        engine_step(engine)
        if inbox.open_ask(journal(tmp_path).read()):
            break
    return world, engine


def choice_race(engine, qid):
    out = multiprocessing.get_context("fork").Queue()

    def child(option):
        try:
            inbox.record_choice(engine, qid, option, None)
            out.put("ok")
        except inbox.AnswerError as error:
            out.put(str(error))
    processes = [multiprocessing.get_context("fork").Process(target=child, args=(o,)) for o in ("a", "b")]
    for process in processes:
        process.start()
    for process in processes:
        process.join(20)
    return sorted(out.get(timeout=5) for _ in processes)


def test_two_choices_one_recorded(tmp_path):
    world, engine = at_worker_question(tmp_path)
    assert choice_race(engine, open_qid(tmp_path)) == ["already answered", "ok"]
    assert len([e for e in journal(tmp_path).read() if e.get("source") == "owner"]) == 1


def post(engine, body):
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=engine.state))
    return api.ROUTES[("POST", "/api/answer")](server, {}, {}, json.dumps(body).encode())


def test_answer_body_needs_one_of(tmp_path):
    world, engine = at_worker_question(tmp_path)
    qid = open_qid(tmp_path)
    assert post(engine, {"qid": qid, "choice": {"option": "a"}, "option": "done"})[0] == 400
    assert post(engine, {"qid": qid})[0] == 400
    assert post(engine, {"qid": qid, "choice": "a"})[0] == 400
    assert post(engine, {"qid": qid, "choice": {"option": 3}})[0] == 400
    assert not any(e.get("source") == "owner" for e in journal(tmp_path).read())


def test_choice_over_the_wire(tmp_path):
    world, engine = at_worker_question(tmp_path)
    qid = open_qid(tmp_path)
    assert post(engine, {"qid": qid, "choice": {"option": "zzz"}})[0] == 409
    assert post(engine, {"qid": qid, "choice": {"option": "a", "text": "now"}}) == (200, {"ok": True})
    assert journal(tmp_path).read()[-1]["data"] == {"option": "a", "label": "The worker runs it", "text": "now"}
    assert post(engine, {"qid": qid, "choice": {"option": "a"}}) == (409, {"error": "already answered"})


def test_old_answer_path_unchanged(tmp_path):
    world, engine = at_merge_question(tmp_path)
    assert post(engine, {"qid": open_qid(tmp_path), "option": "yes"}) == (200, {"ok": True})
    owner = [e for e in journal(tmp_path).read() if e.get("source") == "owner"]
    assert [(e["step"], e["result"]) for e in owner] == [("owner yes on merge", "yes")] and "action" not in owner[0]


def test_api_answers_a_notice_of_journal_zero(tmp_path):
    state = tmp_path / "notices"
    Journal(REPOSITORY, "0", state).append({"asked": "daemon: cannot update", "options": {}, "reason": "dirty", "source": "daemon"})
    engine = SimpleNamespace(repository=REPOSITORY, state=state, loaded=fakes.LOADED)
    qid = f"{REPOSITORY}#0@0"
    assert post(engine, {"qid": qid, "option": "seen"}) == (200, {"ok": True})
    assert Journal(REPOSITORY, "0", state).read()[-1]["result"] == "seen"
    assert post(engine, {"qid": qid, "option": "seen"}) == (409, {"error": "already answered"})
