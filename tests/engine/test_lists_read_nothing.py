"""Lists and reports spend no host request: the task list, the queue, the inbox and the weekly report are built from the
journals and what the daemon read last (`<state>/daemon/facts.json`); the CLI commands ask the running daemon or print from the
same files."""
import json
import shutil
import socket
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, daemon, run, settings, store
from singlepane.engine.journal import Journal
from tests.engine.test_daemon import REPOSITORY, Machine, machine  # noqa: F401  (fixture)


class Counting:
    """A transport that counts every call that reaches the tracker, the code host or git."""

    def __init__(self, inner, calls):
        self.inner, self.calls = inner, calls

    def __getattr__(self, name):
        found = getattr(self.inner, name)
        if not callable(found):
            return found

        def counted(*args, **kwargs):
            self.calls.append(name)
            return found(*args, **kwargs)
        return counted


def counted(machine):
    """Every transport of the machine counts; the list is emptied by the test where counting starts."""
    calls = []
    machine.tracker, machine.host, machine.git = (Counting(part, calls) for part in (machine.tracker, machine.host, machine.git))
    return calls


def seeded(machine):
    """A machine whose daemon polled one open task with a journal, an asked question and an ended-week entry; the calls counted from now."""
    calls = counted(machine)
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    assert calls                                                # the poll is what reads the host
    calls.clear()
    machine.journal(1).append({"step": "merge", "result": "ok", "data": {"pr_url": "https://pr/1"}})
    machine.journal(1).append({"asked": "owner yes on merge", "options": {}, "source": "engine", "head": "h1"})
    return found, calls


def server_of(found):
    return SimpleNamespace(daemon=found, loaded=found.loaded)


def test_the_api_lists_and_the_report_make_no_host_call(machine):
    found, calls = seeded(machine)
    server = server_of(found)
    for path in ("/api/tasks", "/api/queue", "/api/inbox", "/api/report"):
        status, body = api.ROUTES[("GET", path)](server, {}, {}, b"")
        assert status == 200, (path, body)
    assert calls == []
    tasks = api.ROUTES[("GET", "/api/tasks")](server, {}, {}, b"")[1]
    assert tasks[0]["title"] == "task 1"                      # the facts of the poll, not "not read yet"


def test_a_restart_serves_the_lists_from_facts_json(machine, tmp_path):
    found, calls = seeded(machine)
    assert (machine.state / "daemon" / "facts.json").exists()
    again = machine.daemon()                                    # a new daemon: nothing polled yet
    rows = daemon.task_rows(again.loaded, again.engines(), machine.state, again.facts())
    assert [row.title for row in rows] == ["task 1"] and calls == []
    assert [item["ref"] for item in api.ROUTES[("GET", "/api/inbox")](server_of(again), {}, {}, b"")[1]] == [f"{REPOSITORY}#1"]


def test_a_reference_with_no_stored_read_shows_not_read_yet(machine):
    machine.journal(7).append({"started": "worker", "handle": "a", "source": "engine"})
    found = machine.daemon()
    rows = daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())
    assert [(row.reference, row.step) for row in rows] == [(f"{REPOSITORY}#7", "not read yet")]


def test_a_closed_task_is_dropped_from_the_store_alone(machine):
    found, calls = seeded(machine)
    known = found.known[f"{REPOSITORY}#1"]
    from dataclasses import replace
    known.facts = replace(known.facts, closed=True)
    assert daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts()) == [] and calls == []


def test_the_store_round_trips_the_facts_and_the_pr(tmp_path):
    from singlepane.engine.ports import Comment, Facts, Mention, Pr, Task, Thread
    facts = Facts(task=Task(1, "t", "open", "queue", "u", "b"), head="h", base="main", pr=3, checks="passed", closed=False,
                  blocked=(2, "why"), threads=(Thread("c", None, None, False, (Comment("1", "a", "x", "now", False),)),),
                  needs_work=(("t", "c", "u"),), mention=Mention("i", "issue", 1, "a", "b", "u", "now"), members_open=(1, 2))
    entry = store.Entry(facts, Pr(3, "open", "h", "main", "br", "https://pr"), 12.5)
    store.save(tmp_path, store.Stored({"a#1": entry, "a#2": store.Entry(None, None, 0)}))
    assert store.load(tmp_path).references == {"a#1": entry, "a#2": store.Entry(None, None, 0)}


def test_an_unreadable_store_is_empty(tmp_path):
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "facts.json").write_text("{not json")
    assert store.load(tmp_path) == store.Stored()


def args_of(machine, action):
    return SimpleNamespace(config=machine.machine, action=action, week=None)


def test_the_cli_without_a_daemon_prints_from_journals_and_facts_json(machine, monkeypatch, capsys):
    found, calls = seeded(machine)
    fresh = machine.daemon()                                    # a daemon that polled nothing: what the CLI builds for itself
    monkeypatch.setattr(daemon, "Daemon", lambda config, log=None: fresh)
    monkeypatch.setattr(run, "connect", machine.connect)        # the inbox connects an engine for each repository with a journal
    for action in ("tasks", "queue", "inbox", "report"):
        assert cli.run_engine_lists(args_of(machine, action)) == 0, action
    out = capsys.readouterr().out
    assert calls == []
    assert "task 1" in out and "last read" in out and "owner yes on merge" in out


def test_the_cli_tasks_output_is_the_same_before_and_after_the_store_upgrade(machine, monkeypatch, capsys):
    found, calls = seeded(machine)
    path = machine.state / "daemon" / "facts.json"
    flat = {reference: store.encode(entry) for reference, entry in store.load(machine.state).references.items()}
    path.write_text(json.dumps(flat))                           # the file as the first engine wrote it
    monkeypatch.setattr(run, "connect", machine.connect)

    def tasks_out():
        fresh = machine.daemon()
        real = daemon.Daemon
        monkeypatch.setattr(daemon, "Daemon", lambda config, log=None: fresh)
        assert cli.run_engine_lists(args_of(machine, "tasks")) == 0
        monkeypatch.setattr(daemon, "Daemon", real)
        return capsys.readouterr().out
    before = tasks_out()
    store.save(machine.state, store.load(machine.state))        # the upgrade: version 2
    assert "version" in json.loads(path.read_text())
    assert tasks_out() == before and "task 1" in before


def test_the_cli_asks_the_running_daemon(machine, monkeypatch, capsys):
    found, calls = seeded(machine)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    machine.set(f'[api]\nport = {port}\ntoken_file = "{machine.root / "api.token"}"\n[queue]\nparallel = 1\n')
    found.reload(force=True)
    server = api.Server(server_of(found), found.loaded, ports=(port, 0))
    server.start()
    try:
        monkeypatch.setattr(daemon, "running", lambda state: True)
        monkeypatch.setattr(daemon, "Daemon", lambda config, log=None: found)
        assert cli.run_engine_lists(args_of(machine, "tasks")) == 0
        assert "task 1" in capsys.readouterr().out and calls == []
    finally:
        server.stop()


def test_the_page_refreshes_lists_at_most_once_per_list_refresh():
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the page's script")
    import subprocess
    from pathlib import Path
    script = Path(api.__file__).resolve().parent.parent / "web" / "app.js"
    harness = Path(__file__).with_name("page_events.js")
    done = subprocess.run([node, str(harness), str(script)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    found = json.loads(done.stdout.strip().splitlines()[-1])
    assert found["list_requests_in_the_second"] <= 1 and found["list_requests"] == 1       # 20 events in a second: one list read, not 20
    assert found["history_requests"] == 20 and found["history_requests_for_another_ref"] == 0   # a task's screen follows its own journal only


def test_list_refresh_is_a_shipped_setting():
    assert settings.load(None, "/nonexistent/machine.toml").value("api.list_refresh") == 10


def rows_of(found, machine):
    return daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())


def test_a_task_whose_round_ended_and_was_cleaned_up_is_no_row(machine):
    machine.journal(7).append({"step": "merge", "result": "ok", "data": {}})
    machine.journal(7).append({"ended": "merged"})
    machine.journal(7).append({"step": "cleanup", "result": "ok"})
    found = machine.daemon()
    assert rows_of(found, machine) == []
    assert api.ROUTES[("GET", "/api/tasks")](server_of(found), {}, {}, b"")[1] == []
    assert api.ROUTES[("GET", "/api/queue")](server_of(found), {}, {}, b"")[1]["tasks"] == []


def test_a_begun_journal_and_a_queued_reference_are_still_rows(machine):
    machine.journal(7).append({"started": "worker", "handle": "a", "source": "engine"})
    machine.tracker.add(8)
    found = machine.daemon()
    found.tick()
    assert {row.reference for row in rows_of(found, machine)} >= {f"{REPOSITORY}#7", f"{REPOSITORY}#8"}


def test_an_ended_task_with_a_new_round_shows_again(machine):
    machine.journal(7).append({"ended": "merged"})
    machine.journal(7).append({"step": "cleanup", "result": "ok"})
    machine.journal(7).append({"started": "worker", "handle": "b", "source": "engine"})
    found = machine.daemon()
    assert [row.reference for row in rows_of(found, machine)] == [f"{REPOSITORY}#7"]
