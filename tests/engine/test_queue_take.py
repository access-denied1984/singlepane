"""`queue.take`: which cards make the queue: every card in the queue status, or only those `queue.order` names."""
import importlib.util
import sys
from pathlib import Path

import pytest

from singlepane.engine import api, daemon, epics, events, settings, store
from singlepane.engine.refs import Ref
from singlepane.ports.tracker import TrackerError


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


dfakes = load("engine_test_daemon_fakes", "test_daemon.py")


class Tracker(dfakes.FakeTracker):
    def __init__(self):
        super().__init__()
        self.down = False

    def task(self, number):
        if self.down:
            raise TrackerError("the tracker does not answer", 502)
        if number not in self.tasks:
            raise TrackerError(f"#{number} is not there", 404)
        return self.tasks[number]


def queue_toml(take=None, order=(), parallel=9):
    lines = f"[queue]\nparallel = {parallel}\norder = [{', '.join(repr(n) for n in order)}]\n"
    return lines + (f'take = "{take}"\n' if take else "")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    found = dfakes.Machine(tmp_path, queue_toml())
    found.tracker = Tracker()
    return found


def tick(machine, found, seconds=1000):
    machine.time += seconds
    found.tick()


def queue_of(found):
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    status, body = api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")
    assert status == 200
    return body


def test_the_shipped_value_is_status():
    assert settings.load(None, "/nonexistent/machine.toml").value("queue.take") == "status"


def test_another_value_is_refused(machine):
    machine.set(queue_toml(take="labels"))
    with pytest.raises(settings.SettingsError, match="take"):
        settings.load(None, machine.machine)


def test_status_mode_takes_every_ready_card(machine):
    machine.set(queue_toml(order=["demo#2"]))
    for number in (1, 2):
        machine.tracker.add(number)
    machine.tracker.add(3, status="backlog")
    found = machine.daemon()
    found.tick()
    assert machine.calls == [2, 1]
    body = queue_of(found)
    assert body["take"] == {"demo": "status"} and body["not_in_order"] == [] and body["unresolved"] == []


def test_order_mode_takes_only_named(machine):
    machine.set(queue_toml("order", ["demo#3", "demo#1"]))
    for number in (1, 2, 3):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [3, 1]
    assert "demo#2" not in found.known


def test_order_mode_epic_expands_to_open_tasks_in_dependency_order(machine):
    machine.set(queue_toml("order", ["demo#10"]))
    machine.tracker.add(10, status="backlog")
    for number in (1, 2, 3):
        machine.tracker.add(number, status="backlog")
    machine.tracker.add(4, status="backlog", state="closed")
    machine.tracker.members[10] = [1, 2, 3, 4]
    machine.tracker.blocks[1] = [3]
    found = machine.daemon()
    found.tick()
    assert found.order() == ["demo#2", "demo#3", "demo#1"]
    assert machine.calls == [2, 3]                      # 1 waits for its blocker


def test_order_mode_named_task_without_ready_label_taken(machine):
    machine.set(queue_toml("order", ["demo#1", "demo#2"]))
    machine.tracker.add(1, status="backlog")
    machine.tracker.add(2, status=None)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1, 2]


def test_order_mode_unnamed_ready_card_not_started_and_listed(machine):
    machine.set(queue_toml("order", ["demo#1"]))
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    tick(machine, found)
    assert machine.calls == [1]
    body = queue_of(found)
    assert body["not_in_order"] == [{"ref": "demo#2", "title": "task 2"}]
    assert body["order"] == ["demo#1"]
    rows = daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())
    lines = daemon.render_queue(found.loaded, rows, body)
    assert "take: order" in lines[0]
    assert any("not in the order" in line and "demo#2" in line for line in lines)


def test_repository_value_wins(machine):
    machine.set(queue_toml("status", ["demo#1"]))
    machine.engine_file.write_text(machine.engine_file.read_text().replace('engine = "new"\n', 'engine = "new"\nqueue_take = "order"\n'))
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1]
    assert queue_of(found)["take"] == {"demo": "order"}


def test_change_does_not_touch_running_run(machine):
    machine.set(queue_toml(parallel=1))
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1]
    machine.set(queue_toml("order", ["demo#9"], parallel=1))
    found.tick()
    machine.finish(1)
    tick(machine, found)
    tick(machine, found)
    assert set(machine.calls) == {1}                    # the run goes on to its end; task 2 is no longer picked
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["worker"]
    assert "demo#1" in queue_of(found)["order"]


def test_a_change_applies_to_the_next_pick_with_no_wait_for_the_poll(machine):
    machine.set(queue_toml(parallel=1))
    machine.tracker.add(1)
    machine.tracker.add(2)
    machine.tracker.add(3, status="backlog")
    found = machine.daemon()
    found.tick()
    machine.set(queue_toml("order", ["demo#3"]))
    found.tick()
    assert machine.calls == [1, 3]


def test_back_to_status_a_named_card_without_the_label_is_not_started(machine):
    machine.set(queue_toml("order", ["demo#1", "demo#2"], parallel=1))
    machine.tracker.add(1, status="backlog")
    machine.tracker.add(2, status="backlog")
    found = machine.daemon()
    found.tick()
    machine.set(queue_toml("status", parallel=9))
    tick(machine, found)
    assert machine.calls == [1]


def test_nothing_unnamed_starts_while_the_queue_cannot_be_read_after_a_change(machine):
    machine.set(queue_toml(parallel=1))
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    machine.tracker.down = True
    machine.set(queue_toml("order", ["demo#9"]))
    found.tick()
    assert machine.calls == [1]


def test_api_queue_shows_unresolved_names(machine):
    machine.set(queue_toml("order", ["demo#1", "demo#2", "demo#3", "demo#4", "nowhere#5", "demo#pr-7"]))
    machine.tracker.add(1)
    machine.tracker.add(2, state="closed")
    machine.tracker.add(4)
    machine.tracker.add(40, state="closed")
    machine.tracker.members[4] = [40]
    found = machine.daemon()
    found.tick()
    assert queue_of(found)["unresolved"] == [{"ref": "demo#2", "reason": "closed"}, {"ref": "demo#3", "reason": "unknown"},
                                              {"ref": "demo#4", "reason": "no open task"}, {"ref": "nowhere#5", "reason": "unknown"}]
    lines = daemon.render_queue(found.loaded, [], queue_of(found))
    assert any("demo#3" in line and "unknown" in line for line in lines)
    kept = store.load(machine.state).queues["demo"]     # a CLI without a daemon shows the same
    assert ("demo#2", "closed") in kept.unresolved


def test_a_tracker_failure_is_no_unknown_name(machine):
    machine.set(queue_toml("order", ["demo#1"]))
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.tracker.down = True
    tick(machine, found)
    assert queue_of(found)["unresolved"] == []


def test_the_member_of_a_named_epic_goes_into_the_epic_branch_and_a_run_keeps_it(machine):
    """The epic of a member is the one the queue takes: named (order) or labelled (status); a begun member keeps its epic across a change."""
    machine.set(queue_toml("order", ["demo#10"]))
    machine.engine_file.write_text(machine.engine_file.read_text().replace('engine = "new"\n', 'engine = "new"\nepic_branch = true\n'))
    machine.tracker.add(10, status="backlog")
    machine.tracker.add(1, status="backlog")
    machine.tracker.members[10] = [1]
    machine.tracker.epic_of = lambda number: "10"
    engine = machine.connect(settings.load("demo", machine.machine), "demo")
    ref = Ref("demo", "task", "1", "")
    assert epics.route(engine, ref, 1, False).epic == "10"
    text = machine.engine_file.read_text()
    machine.engine_file.write_text(text.replace('take = "order"', 'take = "status"'))
    changed = machine.connect(settings.load("demo", machine.machine), "demo")
    assert epics.route(changed, ref, 1, False) is None          # not begun: the epic is not in the status queue
    epics.journal(changed, "10").append({"target": "main", "epic_branch": "epic/10", "source": "engine"})
    machine.journal(1).append({"step": "branch", "result": "ok", "data": {"target": "main", "epic": "10", "epic_branch": "epic/10"},
                              "source": "engine"})
    assert epics.route(changed, ref, 1, False).branch == "epic/10"


def test_an_epic_named_by_its_workflows_reference_takes_its_tasks(machine):
    machine.set(queue_toml("order", ["demo#epic-10"]))
    for number in (10, 1, 2):
        machine.tracker.add(number, status="backlog")
    machine.tracker.members[10] = [1, 2]
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1, 2]
    assert queue_of(found)["unresolved"] == []
