"""Chat with a task's agent (vataga/engine/chat.py): the outbox, `agent.chat_send`, and who may talk when.

The outside is the fakes of test_run.py; `hermes` is a script on PATH that logs its argv and the agent's starts, in order.
"""
from vataga import shipped
import copy
import importlib.util
import json
import os
import stat
import sys
import threading
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

import pytest

from vataga.engine import api, chat, daemon, inbox, run, settings
from vataga.engine.fleet.solo import Solo
from vataga.engine.journal import Journal


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


fakes = load("engine_test_run_fakes", "test_run.py")
NUMBER, TASK, REPOSITORY, build, drive, engine_step, journal = fakes.NUMBER, fakes.TASK, fakes.REPOSITORY, fakes.build, fakes.drive, fakes.engine_step, fakes.journal
HERMES = "#!{python}\nimport json, os, sys\nwith open(os.environ['CHAT_LOG'], 'a') as log:\n    log.write(json.dumps(sys.argv[1:]) + '\\n')\nprint('echo: ' + sys.argv[-1])\nprint()\nprint('session_id: ' + sys.argv[sys.argv.index('--resume') + 1])\n"


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    """A `hermes` on PATH: logs its argv to `log`, answers `echo: <text>`. Returns the log's reader."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    script = bin_ / "hermes"
    script.write_text(HERMES.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "chat.log"
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CHAT_LOG", str(log))
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def start(tmp_path, script=None, running=0):
    world, agent, engine = build(tmp_path, script or fakes.SCRIPT, running)
    loaded = copy.copy(fakes.LOADED)                                        # the `hermes` fake on PATH answers the messages
    loaded.values = {**loaded.values, "agent.adapter": ("hermes", "machine")}
    engine.loaded = loaded
    original = agent.start

    def logged(*args, **kwargs):
        with open(os.environ["CHAT_LOG"], "a") as log:
            log.write(json.dumps(["START", args[0]]) + "\n")
        return original(*args, **kwargs)
    agent.start = logged
    return world, agent, engine


def sessions(tmp_path):
    return [e["session"] for e in journal(tmp_path).read() if e.get("session")]


def handle_of(agent, role):
    return [m["handle"] for m in agent.started if m["role"] == role][-1]


def test_chat_runs_chat_send_with_the_session(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 5)                                        # the worker is done and its session recorded
    found = chat.send(engine, TASK, "what did you do?")
    assert hermes()[1:] == [["-p", "claude", "chat", "-Q", "--resume", sessions(tmp_path)[-1], "-q", "what did you do?"]]
    assert found["state"] == "replied" and found["reply"] == "echo: what did you do?"        # the trailing session_id line is not the reply
    assert found["ref"] == f"{REPOSITORY}#{NUMBER}" and found["text"] == "what did you do?" and found["error"] is None
    assert chat.get(engine, TASK, found["id"]) == found
    lines = [json.loads(line) for line in (tmp_path / "state" / "chat" / REPOSITORY / f"{NUMBER}.jsonl").read_text().splitlines()]
    assert [(line["id"], line["state"]) for line in lines] == [(found["id"], s) for s in ("queued", "sending", "replied")]


def test_a_failing_command_is_a_failed_message(tmp_path, hermes, monkeypatch):
    world, agent, engine = start(tmp_path)
    drive(engine, 5)
    broken = replace(engine, loaded=Over({"agent.adapter": "hermes", "agents.hermes.chat_send": "false {profile} {session} {text}"}))
    found = chat.send(broken, TASK, "hi")
    assert found["state"] == "failed" and found["error"] and found["reply"] is None


class Over:
    """The shipped settings with some values replaced."""

    def __init__(self, values):
        self.values, self.base = values, fakes.LOADED

    def value(self, key, default=None):
        return self.values.get(key, self.base.value(key, default))

    def __getattr__(self, name):
        return getattr(self.base, name)


def test_while_agent_runs_is_queued_then_flushed(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 6)
    agent.running = 50
    engine_step(engine)                                     # the reviewer starts
    found = chat.send(engine, TASK, "hello")
    assert found["state"] == "queued" and hermes() == [["START", "worker"], ["START", "reviewer"]]
    assert chat.flush(engine, TASK) == []                 # its agent still runs: nothing is sent
    agent.waiting[handle_of(agent, "reviewer")] = 0
    engine_step(engine)                                     # recovery records the reviewer's result and its session
    settled = chat.flush(engine, TASK)
    assert [m["state"] for m in settled] == ["replied"] and settled[0]["session"] == "s-" + handle_of(agent, "reviewer")
    assert hermes()[-1][4:6] == ["--resume", "s-" + handle_of(agent, "reviewer")]


def test_next_role_waits_for_pending_chat(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 6)
    agent.running = 50
    engine_step(engine)                                     # the reviewer starts (it will say no_go)
    assert chat.send(engine, TASK, "wait for me")["state"] == "queued"
    agent.waiting[handle_of(agent, "reviewer")] = 0
    recovered = engine_step(engine)
    assert recovered.result == "no_go" and chat.pending(engine, TASK)        # recovery is never held back by the chat
    assert [e[0] for e in hermes()].count("START") == 2
    started = engine_step(engine)                           # the next worker: the message goes first, with the reviewer's session
    assert started.result == "started"
    log = hermes()
    assert log[-2][:2] == ["-p", "claude"] and log[-1] == ["START", "worker"]
    assert log[-2][5] == "s-" + handle_of(agent, "reviewer") and not chat.pending(engine, TASK)


def test_chat_admitted_during_dispatch_race(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 6)                                        # the reviewer is next
    agent.running = 50
    inside, release, task = threading.Event(), threading.Event(), engine.tracker.task

    def slow(number):                                       # called by run.step under the task's lock
        inside.set()
        release.wait(10)
        return task(number)
    engine.tracker.task = slow
    stepping = threading.Thread(target=engine_step, args=(engine,))
    stepping.start()
    assert inside.wait(10)
    sent = []
    talking = threading.Thread(target=lambda: sent.append(chat.send(engine, TASK, "race")))
    talking.start()
    talking.join(0.3)
    assert talking.is_alive() and sent == []                # admitted only under the step lock
    release.set()
    stepping.join(10)
    talking.join(10)
    assert [m["role"] for m in agent.started] == ["worker", "reviewer"]
    assert sent[0]["state"] == "queued" and ["START", "reviewer"] in hermes() and len(hermes()) == 2     # the step decided; the message waits


def test_restart_resends_sending_without_reply(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 5)
    box = chat.outbox(engine, TASK)
    box.append({"id": "m1", "text": "again", "state": "queued"})
    box.append({"id": "m1", "state": "sending"})            # the daemon died while it was being sent
    assert chat.pending(engine, TASK)
    settled = chat.flush(engine, TASK)
    assert [(m["id"], m["state"], m["reply"]) for m in settled] == [("m1", "replied", "echo: again")]
    assert len(hermes()) == 2 and chat.flush(engine, TASK) == []         # sent again, once: at least once, no more


def test_no_session_409(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    with pytest.raises(chat.NoSessionYet, match="no agent session yet"):
        chat.send(engine, TASK, "anyone?")
    drive(engine, 3)                                        # steps of the engine, no role yet
    with pytest.raises(chat.NoSessionYet):
        chat.send(engine, TASK, "anyone?")
    assert not (tmp_path / "state" / "chat").exists() and hermes() == []
    server = type("S", (), {"daemon": type("D", (), {"engines": lambda self: {REPOSITORY: engine}})()})()
    status, body = api.post_chat(server, {}, {}, json.dumps({"ref": f"{REPOSITORY}#{NUMBER}", "text": "anyone?"}).encode())
    assert (status, body) == (409, {"error": "no agent session yet"})


def test_first_agent_running_queues_then_uses_its_session(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    agent.running = 50
    drive(engine, 4)                                        # the first worker runs: no session yet
    assert sessions(tmp_path) == []
    found = chat.send(engine, TASK, "first words")
    assert found["state"] == "queued"
    agent.waiting[handle_of(agent, "worker")] = 0
    engine_step(engine)                                     # recovery records the worker's session
    assert chat.get(engine, TASK, found["id"])["state"] == "queued"
    settled = chat.flush(engine, TASK)
    assert settled[0]["state"] == "replied" and settled[0]["session"] == sessions(tmp_path)[0]
    assert hermes()[-1][4:6] == ["--resume", sessions(tmp_path)[0]]


def test_step_without_session_fails_queued_message(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    agent.running = 50
    drive(engine, 4)
    found = chat.send(engine, TASK, "first words")
    agent.done[handle_of(agent, "worker")]["session"] = None        # the agent ended without naming a session
    agent.waiting[handle_of(agent, "worker")] = 0
    engine_step(engine)
    assert sessions(tmp_path) == []
    settled = chat.flush(engine, TASK)
    assert [(m["state"], m["error"]) for m in settled] == [("failed", "no agent session")]
    assert chat.get(engine, TASK, found["id"])["state"] == "failed" and hermes() == [["START", "worker"]]


def test_reply_session_equals_journal_session(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 5)
    found = chat.send(engine, TASK, "which session?")
    assert found["session"] == sessions(tmp_path)[-1] == "s-" + handle_of(agent, "worker")


def test_the_daemon_flushes_after_a_step_and_at_start(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    drive(engine, 5)
    box = chat.outbox(engine, TASK)
    box.append({"id": "m1", "text": "left behind", "state": "queued"})
    found = daemon.Daemon.__new__(daemon.Daemon)
    found.state, found.chatting, found.log = engine.state, {}, print
    found.kick = threading.Event()
    found.fleet = Solo(None, engine.state, None)
    found.engine = lambda repository: engine
    found.served = lambda: [REPOSITORY]
    submitted = []
    found.pool = type("P", (), {"submit": lambda self, f, *a: submitted.append((f, a)) or Future()})()
    found.journal = lambda engine, ref: Journal(REPOSITORY, ref.name(), engine.state)
    found.flush_chats()
    assert submitted == [(chat.flush, (engine, TASK))]


def test_chat_send_must_hold_its_placeholders(tmp_path):
    machine = tmp_path / "machine.toml"
    machine.write_text("")
    (tmp_path / "engine.toml").write_text('[agents.hermes]\nchat_send = "hermes --resume {session}"\n')
    with pytest.raises(settings.SettingsError, match="agents.hermes.chat_send.*text"):
        settings.load(None, machine_file=machine, shipped=shipped.DIR)


def test_finished_but_unrecovered_role_keeps_the_message_queued(tmp_path, hermes):
    world, agent, engine = start(tmp_path)
    agent.running = 50
    drive(engine, 4)
    found = chat.send(engine, TASK, "first words")
    agent.running = 0                                       # the agent ended while nobody recovered it
    agent.waiting[handle_of(agent, "worker")] = 0
    assert chat.flush(engine, TASK) == []
    assert chat.get(engine, TASK, found["id"])["state"] == "queued"
    engine_step(engine)                                     # recovery records the session
    assert chat.flush(engine, TASK)[0]["session"] == sessions(tmp_path)[0]


def test_chat_send_gets_tmpdir(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(chat.agents, "chat_argv", lambda *args: ["true"])
    monkeypatch.setattr(chat.agents, "agent_env", lambda *args: {})
    monkeypatch.setattr(chat.subprocess, "run", lambda argv, **kw: seen.append(kw["env"]) or type("Done", (), {"returncode": 0, "stdout": "hi", "stderr": ""})())
    monkeypatch.delenv("TMPDIR", raising=False)
    engine = type("E", (), {"loaded": None})()
    chat.run_command(engine, "p:m", "s", str(tmp_path), "hello")
    chat.run_command(engine, "p:m", "s", None, "hello")
    assert seen[0]["TMPDIR"] == str(tmp_path / ".vataga" / "tmp") and (tmp_path / ".vataga" / "tmp").is_dir()
    assert "TMPDIR" not in seen[1]
