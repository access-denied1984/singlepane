"""`queue.take`: which cards make the queue: every card in the queue status, or only those `queue.order` names."""
from vataga import shipped
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from vataga.engine import api, daemon, epics, events, settings, store
from vataga.engine.refs import Ref
from vataga.ports.tracker import TrackerError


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
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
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
    assert settings.load(None, "/nonexistent/machine.toml", shipped=shipped.DIR).value("queue.take") == "status"


def test_another_value_is_refused(machine):
    machine.set(queue_toml(take="labels"))
    with pytest.raises(settings.SettingsError, match="take"):
        settings.load(None, machine.machine, shipped=shipped.DIR)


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
    engine = machine.connect(settings.load("demo", machine.machine, shipped=shipped.DIR), "demo")
    ref = Ref("demo", "task", "1", "")
    assert epics.route(engine, ref, 1, False).epic == "10"
    text = machine.engine_file.read_text()
    machine.engine_file.write_text(text.replace('take = "order"', 'take = "status"'))
    changed = machine.connect(settings.load("demo", machine.machine, shipped=shipped.DIR), "demo")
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


@pytest.mark.parametrize("take", ["order", "status"])
def test_a_begun_member_keeps_its_epic_after_the_epic_leaves_the_order(machine, take):
    machine.set(queue_toml("order", ["demo#10"]))
    machine.engine_file.write_text(machine.engine_file.read_text().replace('engine = "new"\n', 'engine = "new"\nepic_branch = true\n'))
    machine.tracker.add(10, status="backlog")
    machine.tracker.add(1, status="backlog")
    machine.tracker.members[10] = [1]
    machine.tracker.epic_of = lambda number: "10"
    engine = machine.connect(settings.load("demo", machine.machine, shipped=shipped.DIR), "demo")
    epics.journal(engine, "10").append({"target": "main", "epic_branch": "epic/10", "source": "engine"})
    machine.journal(1).append({"step": "branch", "result": "ok", "data": {"target": "main", "epic": "10", "epic_branch": "epic/10"},
                              "source": "engine"})
    text = machine.engine_file.read_text()
    machine.engine_file.write_text(text.replace("'demo#10'", "").replace('take = "order"', f'take = "{take}"'))
    changed = machine.connect(settings.load("demo", machine.machine, shipped=shipped.DIR), "demo")
    assert changed.loaded.value("queue.order") == []
    assert epics.route(changed, Ref("demo", "task", "1", ""), 1, False).branch == "epic/10"


def put_of(found, given):
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    status, _ = api.ROUTES[("PUT", "/api/queue")](server, {}, {}, json.dumps(given).encode())
    return status, list(found.loaded.value("queue.order"))


def ordered(machine, take, order):
    """A daemon that has read: epic 10 (tasks 1, 2), task 5, the ready card 7 and the closed task 8."""
    machine.set(queue_toml(take, order, parallel=1))
    machine.tracker.add(10, status="backlog" if take == "order" else "queue")
    for number in (1, 2, 5):
        machine.tracker.add(number, status="backlog" if take == "order" else "queue")
    machine.tracker.add(7)
    machine.tracker.add(8, state="closed")
    machine.tracker.members[10] = [1, 2]
    found = machine.daemon()
    found.tick()
    return found


def test_moved_rows_keep_the_epic_and_the_names_without_a_row(machine):
    found = ordered(machine, "order", ["demo#10", "demo#8", "demo#99", "demo#5", "nowhere#3"])
    assert put_of(found, {"rows": ["demo#5", "demo#1", "demo#2"]}) == (200, ["demo#5", "demo#8", "demo#99", "demo#10", "nowhere#3"])
    assert put_of(found, {"rows": ["demo#2", "demo#5", "demo#1"]}) == (200, ["demo#10", "demo#8", "demo#99", "demo#5", "nowhere#3"])


def test_moved_rows_leave_a_name_whose_rows_were_not_moved_in_its_place(machine):
    found = ordered(machine, "order", ["demo#5", "demo#10"])
    assert put_of(found, {"rows": ["demo#2", "demo#1"]}) == (200, ["demo#5", "demo#10"])


def test_moved_rows_name_no_card_the_order_does_not_take(machine):
    found = ordered(machine, "order", ["demo#epic-10", "demo#5"])
    assert put_of(found, {"rows": ["demo#7", "demo#pr-3", "demo#5", "demo#1"]}) == (200, ["demo#pr-3", "demo#5", "demo#epic-10"])


def test_a_task_named_beside_its_epic_moves_by_itself(machine):
    found = ordered(machine, "order", ["demo#10", "demo#2"])
    assert put_of(found, {"rows": ["demo#2", "demo#1"]}) == (200, ["demo#2", "demo#10"])


def test_moved_rows_of_a_repository_that_takes_by_status_are_written(machine):
    found = ordered(machine, "status", ["demo#10"])
    assert put_of(found, {"rows": ["demo#7", "demo#2", "demo#5", "demo#1"]}) == (200, ["demo#7", "demo#10", "demo#5"])


def test_order_is_written_as_given_and_not_beside_rows(machine):
    found = ordered(machine, "order", ["demo#10", "demo#5"])
    assert put_of(found, {"order": ["demo#5"], "rows": ["demo#5"]})[0] == 400
    assert put_of(found, {"rows": [""]})[0] == 400
    assert put_of(found, {"order": ["demo#5"]}) == (200, ["demo#5"])


@pytest.mark.parametrize("take", ["order", "status"])
@pytest.mark.parametrize("epic", ["demo#10", "demo#epic-10"])
def test_api_rows_follow_a_named_epic_and_a_moved_row_keeps_its_place(machine, take, epic):
    found = ordered(machine, take, [epic, "demo#5", "demo#7"])
    rows = [row for row in queue_of(found)["order"] if row in ("demo#1", "demo#2", "demo#5", "demo#7")]
    assert rows == ["demo#1", "demo#2", "demo#5", "demo#7"]
    queued = [task["ref"] for task in queue_of(found)["tasks"] if task["kind"] == "queued"]
    queued.remove("demo#7")
    queued.insert(queued.index("demo#5"), "demo#7")
    assert put_of(found, {"rows": queued}) == (200, [epic, "demo#7", "demo#5"])


def test_a_task_moved_above_the_epic_it_is_named_beside_goes_first(machine):
    machine.set(queue_toml("order", ["demo#2", "demo#10"], parallel=1) + 'mode = "pause"\n')
    for number in (10, 1, 2):
        machine.tracker.add(number, status="backlog")
    machine.tracker.members[10] = [1, 2]
    found = machine.daemon()
    found.tick()
    assert machine.calls == []
    assert found.order() == ["demo#2", "demo#1"]
    assert queue_of(found)["order"] == ["demo#2", "demo#1"]
