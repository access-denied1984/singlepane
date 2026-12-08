"""T1 of the owner interface: a journal whose work has ended is no row, whatever its format; open work is."""
from singlepane import cli
from singlepane.engine import daemon, store
from singlepane.engine.journal import Journal
from tests.engine.test_daemon import REPOSITORY, machine  # noqa: F401  (fixture)
from tests.engine.test_lists_read_nothing import args_of, rows_of


def node(number, state):
    return store.Node(number, f"task {number}", state, (), "", None, None, None)


def stored(machine, nodes=(), tasks=()):
    store.save(machine.state, store.Stored(
        tasks={f"{REPOSITORY}#{n}": store.Listed(f"task {n}", (), "", "", "") for n in tasks},
        queues={REPOSITORY: store.QueueTree(tuple(n.number for n in nodes), {n.number: n for n in nodes}, 0.0)} if nodes else {}))


def cleaned_old_format(machine, number):
    machine.journal(number).append({"step": "merge", "result": "ok", "data": {}})
    machine.journal(number).append({"step": "cleanup", "result": "ok"})     # no `ended` entry


def test_old_format_ended_journal_not_listed(machine):
    cleaned_old_format(machine, 7)
    assert rows_of(machine.daemon(), machine) == []


def test_ended_journal_not_listed(machine):
    machine.journal(7).append({"step": "merge", "result": "ok", "data": {}})
    machine.journal(7).append({"ended": "merged"})
    machine.journal(7).append({"step": "cleanup", "result": "ok"})
    stored(machine, nodes=[node(7, "open")])
    assert rows_of(machine.daemon(), machine) == []


def test_cleaned_closed_task_not_listed(machine):
    cleaned_old_format(machine, 7)
    cleaned_old_format(machine, 8)
    cleaned_old_format(machine, 9)
    stored(machine, nodes=[node(7, "closed"), node(8, "open")], tasks=[9])
    refs = [row.reference for row in rows_of(machine.daemon(), machine)]
    assert refs == [f"{REPOSITORY}#8", f"{REPOSITORY}#9"]          # 7: the tree says closed; 8, 9: a queue still lists them


def test_cleaned_journal_no_queue_lists_is_not_listed(machine):
    cleaned_old_format(machine, 7)
    assert rows_of(machine.daemon(), machine) == []


def test_open_round_shown(machine):
    machine.journal(7).append({"step": "merge", "result": "ok", "data": {}})
    machine.journal(7).append({"ended": "merged"})
    machine.journal(7).append({"step": "cleanup", "result": "ok"})
    machine.journal(7).append({"started": "worker", "handle": "a", "source": "engine"})     # a new round began
    machine.journal(8).append({"started": "worker", "handle": "b", "source": "engine"})
    refs = [row.reference for row in rows_of(machine.daemon(), machine)]
    assert sorted(refs) == [f"{REPOSITORY}#7", f"{REPOSITORY}#8"]


def test_asked_task_shown(machine):
    machine.journal(7).append({"step": "reviewer", "result": "go", "data": {}})
    machine.journal(7).append({"asked": "owner yes on merge", "options": {}, "head": "h1", "source": "daemon"})
    rows = rows_of(machine.daemon(), machine)
    assert [(row.reference, row.state) for row in rows] == [(f"{REPOSITORY}#7", "asks the owner")]


def test_engine_queue_hides_ended(machine, capsys, monkeypatch):
    cleaned_old_format(machine, 7)
    machine.journal(8).append({"started": "worker", "handle": "a", "source": "engine"})
    fresh = machine.daemon()
    monkeypatch.setattr(daemon, "Daemon", lambda config, log=None: fresh)
    monkeypatch.setattr(daemon, "running", lambda state: False)
    assert cli.run_engine_lists(args_of(machine, "queue")) == 0
    out = capsys.readouterr().out
    assert f"{REPOSITORY}#8" in out and f"{REPOSITORY}#7" not in out
