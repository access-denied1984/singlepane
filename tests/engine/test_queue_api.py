"""`POST /api/queue/tasks` and `DELETE /api/queue/tasks`: queueing through the tracker's status."""
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from singlepane.engine import api, daemon, events


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


dfakes = load("engine_test_daemon_fakes", "test_daemon.py")


class NoStatus(Exception):
    reason = "invalid"


class RecordingTracker(dfakes.FakeTracker):
    """Records `(event, n)`; `backlog` may be unmapped, as without `statuses.backlog`."""

    def __init__(self, mapped=("queue", "backlog")):
        super().__init__()
        self.sets, self.mapped = [], mapped

    def set_status(self, number, event):
        if event not in self.mapped:
            raise NoStatus(f"engine: no status for the event {event!r}: set repositories.<name>.statuses.{event}")
        self.sets.append((event, number))
        self.tasks[number] = replace(self.tasks[number], status=event)
        return True


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    found = dfakes.Machine(tmp_path, "[queue]\nparallel = 1\n")
    found.tracker = RecordingTracker()
    return found


def call(found, method, query=None, body=None):
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    raw = json.dumps(body).encode() if body is not None else b""
    status, out = api.ROUTES[(method, "/api/queue/tasks")](server, query or {}, {}, raw)
    return status, out, server


def test_queue_add_sets_tracker_status(machine):
    machine.tracker.add(1, status="backlog")
    machine.tracker.add(2, status="backlog")
    found = machine.daemon()
    status, body, _ = call(found, "POST", body={"ref": "demo#1"})
    assert status == 200 and body["mode"] and "order" in body
    machine.tracker.epic_tasks = lambda n: [] if n == 1 else [1]       # task 2 is an epic
    assert call(found, "POST", body={"ref": "demo#2"})[0] == 200
    assert machine.tracker.sets == [("queue", 1), ("queue", 2)]


def test_queue_remove_sets_backlog(machine):
    machine.tracker.add(1)
    found = machine.daemon()
    status, body, _ = call(found, "DELETE", query={"ref": "demo#1"})
    assert status == 200 and machine.tracker.sets == [("backlog", 1)]


def test_remove_without_backlog_status_409(machine):
    machine.tracker.mapped = ("queue",)
    machine.tracker.add(1)
    status, body, _ = call(machine.daemon(), "DELETE", query={"ref": "demo#1"})
    assert status == 409 and "repositories.<name>.statuses.backlog" in body["error"]


def test_bad_input_and_unknown_repository(machine):
    found = machine.daemon()
    assert call(found, "POST", body={"ref": "nonsense"})[0] == 400
    assert call(found, "POST", body={"ref": "nope#1"})[0] == 404
    assert call(found, "DELETE", query={})[0] == 400


def test_added_task_is_discovered_on_next_poll(machine):
    machine.tracker.add(1, status="backlog")
    found = machine.daemon()
    found.poll()
    assert "demo#1" not in found.known
    assert call(found, "POST", body={"ref": "demo#1"})[0] == 200
    found.poll()
    assert "demo#1" in found.known
