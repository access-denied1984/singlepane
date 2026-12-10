"""The owner's restart of a stopped task: `inbox.restart_task`, `POST /api/task/restart`, `engine restart <reference>`."""
import json
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, daemon, inbox, refs
from vataga.engine.decisions import End
from vataga.engine.journal import Journal
from tests.engine.test_run import LOADED, REPOSITORY, SCRIPT, TASK, build, drive, engine_step, journal, label

STOP = {"action": "stop", "aborted": [], "reason": "stopped by the owner", "source": "owner"}


def stopped(tmp_path, steps=4):
    """A task whose worker ran, stopped by the owner: its round ended."""
    world, agent, engine = build(tmp_path, SCRIPT, running=5)
    drive(engine, steps)
    inbox.stop_task(engine, TASK)                                # the worker runs: `stopping`, then the daemon's stop entry
    journal(tmp_path).append({**STOP, "aborted": ["worker"]})
    return world, agent, engine


def test_restart_after_owner_stop_starts_new_round(tmp_path):
    world, agent, engine = stopped(tmp_path)
    assert isinstance(engine_step(engine).decision, End)
    before = journal(tmp_path).read()
    inbox.restart_task(engine, TASK)
    assert journal(tmp_path).read()[-1] == {"restart": True, "source": "owner", "at": journal(tmp_path).read()[-1]["at"]}
    assert label(engine_step(engine)) == ("take task", "ok")            # the first node again
    assert journal(tmp_path).read()[:len(before)] == before
    seen = [label(o) for o in drive(engine, 3)]
    assert seen[0] == ("branch", "ok")


def test_label_alone_does_not_restart(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    world.status = "ready"
    size = len(journal(tmp_path).read())
    assert isinstance(engine_step(engine).decision, End)
    assert len(journal(tmp_path).read()) == size


@pytest.mark.parametrize("entries", [[], [{"step": "take task", "result": "ok"}], [{"step": "take task", "result": "ok"}, {"ended": "done", "again": ""}]])
def test_restart_refused_when_not_stopped(tmp_path, entries):
    world, agent, engine = build(tmp_path, SCRIPT)
    for entry in entries:
        journal(tmp_path).append(entry)
    with pytest.raises(inbox.AnswerError):
        inbox.restart_task(engine, TASK)
    assert journal(tmp_path).read() == [e for e in journal(tmp_path).read() if "restart" not in e]
    assert len(journal(tmp_path).read()) >= len(entries)


def test_restart_refused_twice_and_after_a_new_round_began(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    inbox.restart_task(engine, TASK)
    with pytest.raises(inbox.AnswerError):
        inbox.restart_task(engine, TASK)
    drive(engine, 3)
    with pytest.raises(inbox.AnswerError):
        inbox.restart_task(engine, TASK)


def test_a_second_stop_can_be_restarted_again(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    inbox.restart_task(engine, TASK)
    drive(engine, 3)
    inbox.stop_task(engine, TASK)
    assert journal(tmp_path).read()[-1]["action"] == "stop"
    assert isinstance(engine_step(engine).decision, End)
    inbox.restart_task(engine, TASK)
    assert label(engine_step(engine)) == ("take task", "ok")
    assert sum("ended" in e for e in journal(tmp_path).read()) == 2     # each round that ended is reported


def test_history_keeps_old_rounds(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    old = journal(tmp_path).read()
    inbox.restart_task(engine, TASK)
    drive(engine, 3)
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=tmp_path / "state", facts=dict,
                                                    kick=SimpleNamespace(set=lambda: None), epics={}), loaded=LOADED)
    status, found = api.get_task(server, {"ref": TASK.text()}, {}, b"")
    assert status == 200
    kept = [{k: v for k, v in e.items() if k != "index"} for e in found["history"][:len(old)]]
    assert kept == old and any(e.get("restart") for e in found["history"])
    assert "restart" not in found["actions"]


def test_a_stopped_task_offers_the_restart(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    assert "restart" in inbox.task_actions(engine, TASK, journal(tmp_path).read())[1]
    inbox.restart_task(engine, TASK)
    assert "restart" not in inbox.task_actions(engine, TASK, journal(tmp_path).read())[1]


def server_of(tmp_path, engine):
    kicked = []
    return SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=tmp_path / "state", facts=dict,
                                                  kick=SimpleNamespace(set=lambda: kicked.append(1))), loaded=LOADED), kicked


def post_restart(server, ref):
    return api.ROUTES[("POST", "/api/task/restart")](server, {}, {}, json.dumps({"ref": ref}).encode())


def test_api_restart_route(tmp_path):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    server, kicked = server_of(tmp_path, engine)
    assert api.ROUTES[("POST", "/api/task/restart")](server, {}, {}, b"{}")[0] == 400
    assert post_restart(server, "nope#7")[0] == 404
    assert post_restart(server, TASK.text()) == (200, {"ok": True}) and kicked == [1]
    assert journal(tmp_path).read()[-1]["restart"] is True
    status, refused = post_restart(server, TASK.text())
    assert status == 409 and "stop" in refused["error"]


def test_cli_restart(tmp_path, monkeypatch, capsys):
    world, agent, engine = stopped(tmp_path)
    engine_step(engine)
    monkeypatch.setattr(cli, "engine_of", lambda args: (engine, refs.parse(LOADED, args.reference)))
    asked = []
    monkeypatch.setattr(daemon, "running", lambda state: False)
    monkeypatch.setattr(api, "ask_local", lambda loaded, path, body: asked.append((path, body)))
    assert cli.run(["engine", "restart", TASK.text()]) == 0
    assert capsys.readouterr().out.splitlines() == [f"restarted {TASK.text()}"] and journal(tmp_path).read()[-1]["restart"] is True
    assert cli.run(["engine", "restart", TASK.text()]) == 1                 # not stopped any more
    assert TASK.text() in capsys.readouterr().err
    monkeypatch.setattr(daemon, "running", lambda state: True)
    assert cli.run(["engine", "restart", TASK.text()]) == 0
    assert asked == [("/api/task/restart", {"ref": TASK.text()})]


def test_cli_restart_refusal_of_the_daemon_is_exit_1(tmp_path, monkeypatch, capsys):
    world, agent, engine = build(tmp_path, SCRIPT)
    monkeypatch.setattr(cli, "engine_of", lambda args: (engine, refs.parse(LOADED, args.reference)))
    monkeypatch.setattr(daemon, "running", lambda state: True)

    def refuse(loaded, path, body):
        raise api.LocalRefused("the task is not stopped")
    monkeypatch.setattr(api, "ask_local", refuse)
    assert cli.run(["engine", "restart", TASK.text()]) == 1
    assert "not stopped" in capsys.readouterr().err
