"""Lists and reports spend no host request: the task list, the queue, the inbox and the weekly report are built from the
journals and what the daemon read last (`<state>/daemon/facts.json`); the CLI commands ask the running daemon or print from the
same files."""
from vataga import shipped
import json
import shutil
import socket
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, daemon, run, settings, store
from vataga.engine.journal import Journal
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


def titled_rows(machine, listed=None, node=None):
    """The rows of a begun task 7 with no stored facts, the store holding the title `listed` in the task list and `node` in the queue tree."""
    machine.journal(7).append({"started": "worker", "handle": "a", "source": "engine"})
    tasks = {} if listed is None else {f"{REPOSITORY}#7": store.Listed(listed, (), "", "", "")}
    queues = {} if node is None else {REPOSITORY: store.QueueTree((7,), {7: store.Node(7, node, "open", (), "", 0, 0, ())}, 0)}
    store.save(machine.state, store.Stored(tasks=tasks, queues=queues))
    found = machine.daemon()
    return daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())


def test_title_from_listed(machine):
    (row,) = titled_rows(machine, listed="from the list", node="from the tree")
    assert (row.title, row.step) == ("from the list", "")
    assert "  step: -" in daemon.render_tasks([row])


@pytest.mark.parametrize("listed", [None, ""])
def test_title_from_tree(machine, listed):
    (row,) = titled_rows(machine, listed=listed, node="from the tree")
    assert (row.title, row.step) == ("from the tree", "")


@pytest.mark.parametrize("listed, node", [(None, None), ("", "")])
def test_not_read_only_without_any_title(machine, listed, node):
    (row,) = titled_rows(machine, listed=listed, node=node)
    assert (row.title, row.step) == ("7", store.NOT_READ)


def test_a_closed_task_is_dropped_from_the_store_alone(machine):
    found, calls = seeded(machine)
    known = found.known[f"{REPOSITORY}#1"]
    from dataclasses import replace
    known.facts = replace(known.facts, closed=True)
    assert daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts()) == [] and calls == []


def test_the_store_round_trips_the_facts_and_the_pr(tmp_path):
    from vataga.engine.ports import Comment, Facts, Mention, Pr, Task, Thread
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
    assert settings.load(None, "/nonexistent/machine.toml", shipped=shipped.DIR).value("api.list_refresh") == 10


def rows_of(found, machine):
    return daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())


def test_a_task_whose_round_ended_and_was_cleaned_up_is_no_row(machine):
    machine.journal(7).append({"step": "merge", "result": "ok", "data": {}})
    machine.journal(7).append({"ended": "merged"})
    machine.journal(7).append({"step": "cleanup", "result": "ok"})
    found = machine.daemon()
    assert rows_of(found, machine) == []
    assert [t["ref"] for t in api.ROUTES[("GET", "/api/tasks")](server_of(found), {}, {}, b"")[1]] == [f"{REPOSITORY}#7"]     # it is delivered: a done row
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


# ---- the Tasks screen: epic, position, kind and the done rows

def delivered(machine, number, **extra):
    machine.journal(number).append({"step": "merge", "result": "ok", "data": {"pr_url": f"https://pr/{number}"}, **extra})
    machine.journal(number).append({"ended": "merged"})
    machine.journal(number).append({"step": "cleanup", "result": "ok"})


def a_week_ago():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) - timedelta(days=7)


def test_done_rows_this_week(machine):
    delivered(machine, 5)
    machine.journal(6).append({"step": "worker", "result": "done"})        # begun, not delivered
    found = machine.daemon()
    rows = daemon.done_rows(found.loaded, machine.state, found.facts(), a_week_ago())
    assert [(row.reference, row.kind, row.state, row.pr) for row in rows] == [(f"{REPOSITORY}#5", "done", "done", "https://pr/5")]
    from datetime import datetime, timedelta, timezone
    assert daemon.done_rows(found.loaded, machine.state, found.facts(), datetime.now(timezone.utc) + timedelta(days=1)) == []


def test_queue_api_unchanged_with_done_tasks(machine):
    found, calls = seeded(machine)
    delivered(machine, 5)
    server = server_of(found)
    tasks = api.ROUTES[("GET", "/api/tasks")](server, {}, {}, b"")[1]
    assert {(t["ref"], t["kind"]) for t in tasks} == {(f"{REPOSITORY}#1", "now"), (f"{REPOSITORY}#5", "done")}
    queue = api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")[1]
    assert queue["order"] == [f"{REPOSITORY}#1"] and [t["ref"] for t in queue["tasks"]] == [f"{REPOSITORY}#1"]
    assert calls == []


def test_a_queued_reference_has_kind_queued(machine):
    machine.tracker.add(1)
    machine.tracker.add(8)
    found = machine.daemon()
    found.tick()
    kinds = {t["ref"]: t["kind"] for t in api.ROUTES[("GET", "/api/tasks")](server_of(found), {}, {}, b"")[1]}
    assert sorted(kinds.values()) == ["now", "queued"]          # parallel 1: one begun, one waiting


def epic_rows(found, machine):
    return {t["ref"]: t for t in api.ROUTES[("GET", "/api/tasks")](server_of(found), {}, {}, b"")[1]}


def test_rows_carry_epic_and_position(machine):
    from tests.engine.test_daemon import with_epic
    found = with_epic(machine)
    found.tick()
    rows = epic_rows(found, machine)
    row = rows[f"{REPOSITORY}#13"]
    assert row["epic"] == {"ref": f"{REPOSITORY}#10", "title": found.epics_stored()[f"{REPOSITORY}#10"].title, "done": 2, "all": 7, "read": True}
    assert row["position"] == found.epics_stored()[f"{REPOSITORY}#10"].order.index(13) + 1


def test_row_epic_not_read(machine):
    from tests.engine.test_daemon import with_epic
    found = with_epic(machine)
    found.tick()
    found.epic_snap.clear()
    found.epic_where.clear()                                # the epic is known, its first snapshot is not read yet
    row = epic_rows(found, machine)[f"{REPOSITORY}#13"]
    assert row["epic"] == {"ref": f"{REPOSITORY}#10", "read": False} and row["position"] is None


def test_row_no_epic(machine):
    found, calls = seeded(machine)
    row = epic_rows(found, machine)[f"{REPOSITORY}#1"]
    assert row["epic"] is None and row["position"] is None


def test_a_task_answer_carries_its_row(machine):
    machine.tracker.add(5)
    found, calls = seeded(machine)
    delivered(machine, 5)
    server = server_of(found)
    one = api.ROUTES[("GET", "/api/task")](server, {"ref": f"{REPOSITORY}#1"}, {}, b"")[1]
    assert one["row"]["ref"] == f"{REPOSITORY}#1" and one["row"]["kind"] == "now" and one["history"]
    gone = api.ROUTES[("GET", "/api/task")](server, {"ref": f"{REPOSITORY}#5"}, {}, b"")[1]
    assert gone["row"]["kind"] == "done"
    machine.tracker.add(6)
    unlisted = api.ROUTES[("GET", "/api/task")](server, {"ref": f"{REPOSITORY}#6"}, {}, b"")[1]
    assert unlisted["row"] is None
