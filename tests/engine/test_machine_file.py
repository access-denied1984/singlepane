"""Edits of the machine's engine.toml: `machine_file.set_values` and `PUT /api/queue`.

The daemon is the Machine of test_daemon.py; the API handler is called as in test_answers.py.
"""
import importlib.util
import json
import multiprocessing
import sys
from pathlib import Path

import pytest

from singlepane.engine import api, events, machine_file, settings


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


dfakes = load("engine_test_daemon_fakes", "test_daemon.py")

ENGINE = """# the owner's file
[queue]
parallel = 1                 # keep it low
mode = "always"
order = [
    "acme/demo#1",   # first
    "acme/demo#2",
]
schedule = []

# a comment between tables
"""


def machine_with(tmp_path, monkeypatch, queue=ENGINE):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = dfakes.Machine(tmp_path, "")
    machine.engine_file.write_text(machine.engine_file.read_text() + "\n" + queue)
    return machine


def put(found, change):
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    status, body = api.ROUTES[("PUT", "/api/queue")](server, {}, {}, json.dumps(change).encode())
    return status, body, server


def test_put_queue_changes_only_that_key(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    machine.tracker.add(1)
    before = machine.engine_file.read_text()
    status, body, server = put(found, {"mode": "pause"})
    after = machine.engine_file.read_text()
    assert status == 200 and body["mode"] == "pause"
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert changed == [('mode = "always"', 'mode = "pause"')] and len(before.splitlines()) == len(after.splitlines())
    assert machine.machine.read_text() == ""
    status, body, server = put(found, {"parallel": 3, "order": ["acme/demo#2", "acme/demo#1"]})
    assert status == 200
    shown = api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")[1]
    assert (shown["mode"], shown["parallel"]) == ("pause", 3)
    assert settings.load(None, machine.machine).value("queue.order") == ["acme/demo#2", "acme/demo#1"]
    assert "# keep it low" in machine.engine_file.read_text() and "# a comment between tables" in machine.engine_file.read_text()


def test_missing_key_and_missing_table_are_added(tmp_path):
    assert machine_file.edit("[queue]\nparallel = 2\n\n[daemon]\nfailures = 3\n", {"mode": "pause"}) == \
        '[queue]\nparallel = 2\nmode = "pause"\n\n[daemon]\nfailures = 3\n'
    assert machine_file.edit("[daemon]\nfailures = 3", {"mode": "pause"}) == '[daemon]\nfailures = 3\n\n[queue]\nmode = "pause"\n'
    assert machine_file.edit("", {"parallel": 2}) == "[queue]\nparallel = 2\n"
    assert machine_file.edit("[queue]\n", {"order": ["a#1"]}) == '[queue]\norder = ["a#1"]\n'
    other = "[repositories.x]\nmode = \"keep\"\n"
    assert machine_file.edit(other, {"mode": "pause"}).startswith(other)
    file = tmp_path / "engine.toml"
    machine_file.set_values(file, {"mode": "pause"}, 3)
    assert file.read_text() == '[queue]\nmode = "pause"\n'


def test_edit_during_window_retries(tmp_path, monkeypatch):
    file = tmp_path / "engine.toml"
    file.write_text('[queue]\nmode = "always"\n')
    real, calls = machine_file.read, []

    def read(path):
        calls.append(1)
        if len(calls) == 2:         # the compare right before the replace: an editor wrote in the window
            Path(path).write_text('[queue]\nmode = "always"\n[daemon]\nfailures = 4\n')
        return real(path)

    monkeypatch.setattr(machine_file, "read", read)
    machine_file.set_values(file, {"mode": "pause"}, 3)
    assert file.read_text() == '[queue]\nmode = "pause"\n[daemon]\nfailures = 4\n'
    assert len(calls) == 4 and not list(tmp_path.glob("*.tmp"))


def test_busy_after_retries(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    real, count = machine_file.read, []

    def read(path):
        count.append(1)
        if len(count) % 2 == 0:
            Path(path).write_text(Path(path).read_text() + "# again\n")
        return real(path)

    monkeypatch.setattr(machine_file, "read", read)
    before = machine.engine_file.read_text()
    with pytest.raises(machine_file.Busy):
        machine_file.set_values(machine.engine_file, {"mode": "pause"}, 2)
    status, body, server = put(found, {"mode": "pause"})
    assert (status, body) == (409, {"error": "settings file busy"}) and server.events.last() == 0
    assert 'mode = "pause"' not in machine.engine_file.read_text() and machine.engine_file.read_text().startswith(before)
    assert not list(tmp_path.glob("*.tmp"))


def writer(file, key, value):
    for _ in range(25):
        machine_file.set_values(Path(file), {key: value}, 50)


def test_two_api_updates_both_kept(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("# mine\n[queue]\nparallel = 1\n")
    context = multiprocessing.get_context("fork")
    first = context.Process(target=writer, args=(file, "mode", "pause"))
    second = context.Process(target=writer, args=(file, "parallel", 4))
    first.start(), second.start()
    first.join(30), second.join(30)
    assert first.exitcode == 0 and second.exitcode == 0
    assert file.read_text() == '# mine\n[queue]\nparallel = 4\nmode = "pause"\n'


def test_queue_event_after_commit(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    seen = []
    real = server.events.append
    server.events.append = lambda kind, data, key=None: (seen.append((kind, 'mode = "pause"' in machine.engine_file.read_text())), real(kind, data, key))[1]
    status, body = api.ROUTES[("PUT", "/api/queue")](server, {}, {}, b'{"mode": "pause"}')
    assert status == 200 and seen == [("queue", True)]
    last = json.loads(server.events.path.read_text().splitlines()[-1])
    assert last["kind"] == "queue" and last["queue"]["mode"] == "pause"
    machine.engine_file.write_text(machine.engine_file.read_text())
    monkeypatch.setattr(machine_file, "set_values", lambda *a: (_ for _ in ()).throw(machine_file.Busy()))
    api.ROUTES[("PUT", "/api/queue")](server, {}, {}, b'{"mode": "always"}')
    assert len(server.events.path.read_text().splitlines()) == 1        # a refused edit leaves no event


@pytest.mark.parametrize("change", [{}, {"mode": "bogus"}, {"parallel": 0}, {"parallel": True}, {"order": "a#1"}, {"order": ["nonsense"]}, {"x": 1}])
def test_bad_body_is_400(tmp_path, monkeypatch, change):
    found = machine_with(tmp_path, monkeypatch).daemon()
    status, _, _ = put(found, change)
    assert status == 400
