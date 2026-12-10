"""The bridge (vataga/engine/bridge.py): an adapter in any language is a process that speaks JSON lines; the example adapter
(examples/adapters/file-tracker/index.js, run by `node`) serves the tracker port over a JSON file.

Misbehaving adapters are the example wrapped in a few lines of JavaScript: it answers its `hello` and then, once (a marker file
keeps the second process well-behaved), does what the test wants instead of answering.
"""
from vataga import shipped
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import bridge, guard, run, settings, trackers
from vataga.engine.ports import Epic, IncompleteRead, Mention, QueueEntry, Task
from vataga.ports.tracker import TrackerError
from tests.engine import test_run

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "adapters" / "file-tracker" / "index.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed: the example adapter cannot run")

DATA = {"tasks": [
    {"number": 1, "title": "one", "state": "open", "status": "queue", "url": "https://t/1", "body": "first", "updated": "u1", "blockers": [2], "epic": "E1"},
    {"number": 2, "title": "two", "state": "open", "status": "queue", "url": "https://t/2", "body": "", "updated": "u2", "blockers": [], "epic": "E1"},
    {"number": 3, "title": "three", "state": "closed", "status": None, "url": "", "body": "", "updated": "", "blockers": [], "epic": None},
    {"number": 7, "title": "calc: add power", "state": "open", "status": "ready", "url": "https://t/7", "body": "the body", "updated": "", "blockers": [], "epic": None},
], "epics": [
    {"id": "E1", "title": "epic one", "state": "open", "status": "queue", "url": "https://t/e1", "body": "group", "updated": "e"},
], "mentions": [
    {"id": "issue-5", "where": "issue", "number": 1, "author": "ann", "body": "hey @me look", "url": "https://t/1#5", "updated": "2026-01-02"},
]}


class Setup:
    """A machine whose `[adapters.file]` is the example over a data file; `load` builds the settings for the repository."""

    def __init__(self, tmp_path):
        self.root, self.data = tmp_path, tmp_path / "data.json"
        self.data.write_text(json.dumps(DATA))
        (tmp_path / "machine.toml").write_text("")
        self.adapter = {"command": ["node", str(EXAMPLE)], "timeout": 10, "restart_wait": 0}
        self.repository = 'engine = "new"\ntracker = "process:file"\n'
        self.extra = ""
        self.more = {}          # more keys of `[adapters.file.settings]`

    def toml(self):
        lines = ['[skills]\nadapter = "none"\n[adapters.file]']
        lines += [f"{key} = {json.dumps(value)}" for key, value in self.adapter.items()]
        lines += [f'[adapters.file.settings]\nfile = {json.dumps(str(self.data))}', *(f"{key} = {json.dumps(value)}" for key, value in self.more.items()),
                  "[adapters.file.env]"]
        lines += [f"{key} = {json.dumps(value)}" for key, value in getattr(self, "env", {}).items()]
        return "\n".join(lines) + f'\n[repositories.demo]\n{self.repository}[repositories.demo.statuses]\nqueue = "queue"\ntaken = "taken"\ndone = "done"\n' + self.extra

    def load(self):
        (self.root / "engine.toml").write_text(self.toml())
        return settings.load("demo", self.root / "machine.toml", shipped=shipped.DIR)

    def tasks(self):
        return {one["number"]: one for one in json.loads(self.data.read_text())["tasks"]}

    def wrapper(self, before="", start="", methods=""):
        """An adapter: the example, with `before(request, out)` run first (JavaScript; `return true` takes the request over)."""
        file = self.root / "wrapper.js"
        file.write_text(f'''const fs = require("fs");
const {{methods, serve}} = require({json.dumps(str(EXAMPLE))});
const first = (name) => {{ const mark = {json.dumps(str(self.root))} + "/mark-" + name; if (fs.existsSync(mark)) return false; fs.writeFileSync(mark, "1"); return true; }};
{methods}
{start}
serve(methods, {{before(request, out) {{ {before}
  return false; }}}});
''')
        self.adapter["command"] = ["node", str(file)]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    logs = []
    monkeypatch.setattr(bridge, "LOG", logs.append)
    found = Setup(tmp_path)
    found.logs = logs
    yield found
    bridge.stop_all()


def tracker_of(setup):
    return trackers.connect_tracker(setup.load(), "demo")


def log_has(setup, text, wait=3.0):
    end = time.time() + wait
    while time.time() < end:
        if any(text in line for line in setup.logs):
            return True
        time.sleep(0.02)
    return False


# ---- hello and the ports

def test_hello_asks_for_the_tracker_port_only_when_only_the_tracker_names_the_adapter(setup):
    loaded = setup.load()
    assert bridge.ports_of(loaded, "file", "demo") == ("tracker",)
    process = bridge.process_for(loaded, "file", "demo")
    assert process.ports == ("tracker",) and sorted(process.methods) == ["tracker"]
    assert "mentions" in process.methods["tracker"]


def test_hello_asks_for_tracker_and_host_when_the_code_host_names_the_same_adapter(setup):
    setup.repository += 'code_host = "process:file"\n'
    loaded = setup.load()
    assert bridge.ports_of(loaded, "file", "demo") == ("tracker", "host")
    assert bridge.ports_of(loaded, "other", "demo") == ()


def test_the_notify_port_is_asked_for_when_the_notifier_names_the_adapter_and_no_repository(setup):
    loaded = setup.load()
    loaded.values["telegram.via"] = ("process:file", "machine")
    assert bridge.ports_of(loaded, "file", None) == ("notify",)
    assert bridge.ports_of(loaded, "file", "demo") == ("tracker",)


def test_two_threads_connecting_at_once_start_one_process(setup, monkeypatch):
    loaded, started, found = setup.load(), [], []
    real = subprocess.Popen
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *a, **k: (started.append(a), real(*a, **k))[1])
    gate = threading.Barrier(2)

    def connect():
        gate.wait()
        found.append(bridge.process_for(loaded, "file", "demo"))

    threads = [threading.Thread(target=connect) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(started) == 1 and found[0] is found[1]


def test_a_missing_method_at_hello_refuses_the_repository_naming_it(setup):
    setup.wrapper(methods="delete methods.tracker.mentions;")
    with pytest.raises(bridge.AdapterError, match="mentions"):
        tracker_of(setup)


def test_a_protocol_the_adapter_does_not_speak_is_refused(setup):
    setup.wrapper(before='if (request.method === "hello") { out({jsonrpc: "2.0", id: request.id, result: {protocol: 2, methods: {}}}); return true; }')
    with pytest.raises(bridge.AdapterError, match="protocol"):
        tracker_of(setup)


def test_an_adapter_that_never_answers_hello_is_killed_after_the_timeout(setup):
    setup.adapter["timeout"] = 1
    setup.wrapper(before='if (request.method === "hello") return true;')
    started = time.time()
    with pytest.raises(bridge.AdapterError) as caught:
        tracker_of(setup)
    assert time.time() - started < 4 and caught.value.kind == "transient"


def test_a_failed_hello_keeps_the_restart_wait_for_the_next_start(setup):
    setup.adapter["restart_wait"] = 6
    setup.wrapper(before='if (request.method === "hello") { process.exit(1); }')
    loaded = setup.load()
    with pytest.raises(bridge.AdapterError):
        bridge.process_for(loaded, "file", "demo")
    started = time.time()
    with pytest.raises(bridge.AdapterError):
        bridge.process_for(loaded, "file", "demo")
    assert time.time() - started >= 5


def test_a_hanging_hello_does_not_hold_up_another_repository(setup):
    setup.adapter["timeout"] = 3
    setup.wrapper(before='if (request.method === "hello" && request.params.repository === "slow") return true;')
    setup.extra += '[repositories.slow]\nengine = "new"\ntracker = "process:file"\n[repositories.slow.statuses]\nqueue = "queue"\ntaken = "taken"\ndone = "done"\n'
    loaded = setup.load()
    slow = threading.Thread(target=lambda: pytest.raises(bridge.AdapterError, bridge.process_for, loaded, "file", "slow"))
    slow.start()
    time.sleep(0.5)
    started = time.time()
    bridge.process_for(loaded, "file", "demo")
    assert time.time() - started < 2
    slow.join()


# ---- the settings

def test_the_repository_table_is_the_defaults_overlaid_by_the_repository_without_a_secret(setup):
    setup.extra = '[repositories.demo.webhooks]\ngithub = true\n'
    setup.repository += 'token_file = "/run/secret/token"\nmerge_method = "squash"\n'
    loaded = setup.load()
    loaded.values["repositories.demo.api_token"] = ("not-to-be-sent", "machine")
    loaded.segments["repositories.demo.api_token"] = ("repositories", "demo", "api_token")
    table = settings.repository_table(loaded, "demo")
    assert table["statuses"] == {"queue": "queue", "taken": "taken", "done": "done"}
    assert table["merge_method"] == "squash" and table["remote"] == "origin" and table["webhooks"]["github"] is True
    assert table["token_file"] == "/run/secret/token" and "api_token" not in table
    assert "not-to-be-sent" not in json.dumps(table)


def test_the_knobs_have_shipped_values_and_a_bad_one_is_refused(setup):
    loaded = setup.load()
    assert [loaded.value(f"adapter_defaults.{key}") for key in ("timeout", "restart_wait", "max_line", "log_line")] == [60, 5, 1048576, 2000]
    setup.adapter["timeout"] = 0
    with pytest.raises(settings.SettingsError, match="timeout"):
        setup.load()


def test_a_tracker_that_names_an_adapter_without_a_command_is_refused(setup):
    setup.repository = 'engine = "new"\ntracker = "process:nosuch"\n'
    with pytest.raises(settings.SettingsError, match="nosuch"):
        setup.load()


def test_only_the_first_word_of_a_command_that_starts_with_a_tilde_is_a_path_unless_the_others_do_too(setup, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")
    setup.adapter["command"] = ["~/x/run", "--flag", "~/y"]
    assert bridge.command_of(setup.load(), "file") == ["/home/someone/x/run", "--flag", "/home/someone/y"]


# ---- every method through the file

def test_every_tracker_method_round_trips_through_the_file(setup):
    tracker = tracker_of(setup)
    assert tracker.task(1) == Task(1, "one", "open", "queue", "https://t/1", "first", "u1")
    assert tracker.queue() == [QueueEntry("task", task=Task(1, "one", "open", "queue", "https://t/1", "first", "u1")),
                               QueueEntry("task", task=Task(2, "two", "open", "queue", "https://t/2", "", "u2")),
                               QueueEntry("epic", epic=Epic("E1", "epic one", "open", "queue", "https://t/e1", "group", "e"))]
    assert tracker.blockers(1) == [2] and tracker.blockers(2) == []
    assert tracker.closing_reference(1) == "Closes #1"
    assert tracker.epic("E1").title == "epic one" and tracker.epic_tasks("E1") == [1, 2]
    assert tracker.epic_of(1) == "E1" and tracker.epic_of(3) is None
    assert tracker.set_status(1, "taken") is True and tracker.set_status(1, "taken") is False
    assert setup.tasks()[1]["status"] == "taken"
    assert tracker.set_epic_status("E1", "taken") is True and tracker.epic("E1").status == "taken"
    assert tracker.close(2, "completed") is True and tracker.close(2, "completed") is False
    assert tracker.task(2).state == "closed" and tracker.blockers(1) == []
    assert tracker.close_epic("E1", "completed") is True and tracker.epic("E1").state == "closed"
    children = tracker.split(7, [{"title": "part a", "body": "a"}, {"title": "part b"}])
    assert len(children) == 2 and tracker.split(7, [{"title": "part a", "body": "a"}, {"title": "part b"}]) == children
    assert [tracker.task(n).title for n in children] == ["part a", "part b"]
    assert tracker.mentions("me", "2026-01-01") == [Mention("issue-5", "issue", 1, "ann", "hey @me look", "https://t/1#5", "2026-01-02")]
    assert tracker.mentions("me", "2026-01-02") == [] and tracker.mention("nope") is None and tracker.mention("issue-5").number == 1


def test_bridge_add_blocker_round_trip(setup):
    tracker = tracker_of(setup)
    assert tracker.blocking(2) == [1] and tracker.blocking(1) == []
    assert tracker.add_blocker(2, 7) is True and tracker.add_blocker(2, 7) is False
    assert setup.tasks()[2]["blockers"] == [7] and tracker.blockers(2) == [7] and tracker.blocking(7) == [2]
    tracker.close(2, "completed")
    assert tracker.blocking(7) == []        # a closed task is no longer blocked


def test_set_status_sends_the_resolved_status_and_the_proxy_exposes_the_statuses(setup):
    text = setup.toml().replace('taken = "taken"', 'taken = "In progress"')
    (setup.root / "engine.toml").write_text(text)
    tracker = trackers.connect_tracker(settings.load("demo", setup.root / "machine.toml", shipped=shipped.DIR), "demo")
    assert tracker.statuses == {"queue": "queue", "taken": "In progress", "done": "done"}
    tracker.set_status(1, "taken")
    assert setup.tasks()[1]["status"] == "In progress"
    with pytest.raises(TrackerError, match="no status"):
        tracker.set_status(1, "nonsense")


def test_a_not_found_error_is_a_tracker_error_of_that_kind(setup):
    tracker = tracker_of(setup)
    with pytest.raises(TrackerError) as caught:
        tracker.task(99)
    assert caught.value.kind == "not_found" and "99" in str(caught.value)


def test_calls_from_two_threads_are_serialized_and_their_answers_do_not_cross(setup):
    tracker, wrong = tracker_of(setup), []

    def read(number, title):
        for _ in range(40):
            if tracker.task(number).title != title:
                wrong.append(number)

    threads = [threading.Thread(target=read, args=args) for args in ((1, "one"), (2, "two"), (7, "calc: add power"))]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert wrong == []


# ---- an adapter that misbehaves

FAULTS = {
    "a stray line": ('process.stdout.write("stray console.log output of the adapter\\n");', 10_000),
    "a huge line": ('process.stdout.write("x".repeat(5000) + "\\n");', 1000),
    "a wrong id": ('out({jsonrpc: "2.0", id: request.id + 100, result: {}});', 10_000),
    "the end of its output": ("process.exit(0);", 10_000),
    "a hang": ("", 10_000),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_a_broken_answer_fails_the_call_as_transient_and_the_next_call_starts_a_new_process(setup, fault):
    code, max_line = FAULTS[fault]
    setup.adapter.update(max_line=max_line, timeout=1 if fault == "a hang" else 10, log_line=20)
    setup.wrapper(before=f'if (request.method === "tracker.task" && first("task")) {{ {code} return true; }}')
    tracker = tracker_of(setup)
    first = bridge.process_for(setup.load(), "file", "demo").pid()
    started = time.time()
    with pytest.raises(TrackerError) as caught:
        tracker.task(1)
    assert caught.value.kind == "transient" and time.time() - started < 5
    assert tracker.task(1).title == "one"
    assert bridge.process_for(setup.load(), "file", "demo").pid() != first


def test_a_stray_line_is_logged_cut_at_log_line(setup):
    setup.adapter.update(log_line=10)
    setup.wrapper(before='if (request.method === "tracker.task" && first("task")) { process.stdout.write("stray console.log output of the adapter\\n"); return true; }')
    with pytest.raises(TrackerError):
        tracker_of(setup).task(1)
    assert any("stray cons" in line and "stray console.log" not in line for line in setup.logs)


def test_an_answer_with_a_wrong_type_in_a_nested_field_fails_validation_naming_it(setup):
    setup.wrapper(before='if (request.method === "tracker.task") { out({jsonrpc: "2.0", id: request.id, result: {number: 1, title: "t", state: 3, status: null}}); return true; }')
    tracker = tracker_of(setup)
    with pytest.raises(TrackerError, match="state") as caught:
        tracker.task(1)
    assert caught.value.kind == "other"


def test_a_wrong_type_inside_the_queue_names_the_path(setup):
    setup.wrapper(before='if (request.method === "tracker.queue") { out({jsonrpc: "2.0", id: request.id, result: [{kind: "task", task: {number: 1, title: "t", state: 3, status: null}}]}); return true; }')
    with pytest.raises(TrackerError, match=r"\[0\].*task.*state"):
        tracker_of(setup).queue()


def test_a_paged_read_that_could_not_finish_raises_incomplete_read(setup):
    setup.wrapper(before='if (request.method === "tracker.queue") { out({jsonrpc: "2.0", id: request.id, error: {code: 1, message: "page 2 failed", data: {kind: "incomplete"}}}); return true; }')
    with pytest.raises(IncompleteRead):
        tracker_of(setup).queue()


# ---- stderr, secrets

def test_stderr_lines_reach_the_log_cut_and_without_a_credential(setup):
    token = setup.root / "adapter.token"
    token.write_text("s3cr3t-from-a-file\n")
    setup.env = {"TOKEN": f"{{file:{token}}}"}
    setup.adapter["log_line"] = 10
    setup.wrapper(start='console.error("token " + process.env.TOKEN); console.error("y".repeat(50));')
    tracker_of(setup)
    assert log_has(setup, "***") and log_has(setup, "y" * 10)
    assert not any("s3cr3t" in line for line in setup.logs) and not any("y" * 11 in line for line in setup.logs)


def test_a_credential_from_env_or_a_token_file_never_reaches_the_log_or_an_error(setup):
    token, other = setup.root / "adapter.token", setup.root / "repo.token"
    token.write_text("env-credential-123\n")
    other.write_text("path-credential-456\n")
    setup.env = {"TOKEN": f"{{file:{token}}}", "WHERE": str(other)}
    setup.repository += f'token_file = {json.dumps(str(other))}\n'
    setup.wrapper(start='console.error("leak " + fs.readFileSync(process.env.WHERE, "utf8").trim()); console.error("leak " + process.env.TOKEN);',
                  before='if (request.method === "tracker.task") { out({jsonrpc: "2.0", id: request.id, error: {code: 1, message: "denied for " + process.env.TOKEN + " and " + fs.readFileSync(process.env.WHERE, "utf8").trim(), data: {kind: "other"}}}); return true; }')
    tracker = tracker_of(setup)
    with pytest.raises(TrackerError) as caught:
        tracker.task(1)
    assert "***" in str(caught.value) and "credential" not in str(caught.value)
    assert log_has(setup, "***")
    time.sleep(0.2)
    assert not any("credential" in line for line in setup.logs)


# ---- the guard

def test_a_public_repository_refuses_a_forbidden_word_in_a_split_before_the_adapter_is_called(setup):
    engine = SimpleNamespace(tracker=tracker_of(setup), host=SimpleNamespace(), git=SimpleNamespace())
    guard.protect(engine, terms=lambda: ["forbidden"])
    before = setup.data.read_text()
    with pytest.raises(guard.Forbidden):
        engine.tracker.split(7, [{"title": "a forbidden title", "body": ""}])
    with pytest.raises(guard.Forbidden):
        engine.tracker.close(1, "forbidden")
    assert setup.data.read_text() == before
    assert engine.tracker.set_status(1, "taken") is True       # a clean write passes the guard and reaches the file


# ---- the task workflow

def test_the_task_workflow_reaches_open_pr_over_a_process_tracker(setup, tmp_path):
    loaded = setup.load()
    world = test_run.World(tmp_path)
    agent = test_run.Agent(world, test_run.SCRIPT)
    engine = run.Engine(loaded, "demo", trackers.connect_tracker(loaded, "demo"), test_run.Host(world), test_run.Git(world), agent,
                        state=tmp_path / "state", choose=test_run.PICK)
    ref = test_run.Ref("demo", "task", "7", "")
    seen = [test_run.label(run.step(engine, ref)) for _ in range(15)]
    assert seen[0] == ("take task", "ok") and seen[-1] == ("open PR", "ok")
    assert world.created == 1 and world.opened[0] == "calc: add power"
    assert setup.tasks()[7]["status"] == "taken"


# ---- a settings reload

def test_changing_the_adapters_table_and_reloading_stops_and_restarts_the_process(setup):
    first = bridge.process_for(setup.load(), "file", "demo")
    pid = first.pid()
    assert bridge.process_for(setup.load(), "file", "demo") is first
    setup.adapter["timeout"] = 11
    changed = setup.load()
    bridge.stop_changed(changed)
    assert first.pid() is None
    second = bridge.process_for(changed, "file", "demo")
    assert second is not first and second.pid() not in (None, pid)


def test_a_reload_that_changes_nothing_keeps_the_process(setup):
    first = bridge.process_for(setup.load(), "file", "demo")
    bridge.stop_changed(setup.load())
    assert first.pid() is not None and bridge.process_for(setup.load(), "file", "demo") is first


# ---- the validator

def test_the_validator_checks_the_subset_it_is_given():
    schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}, "b": {"type": "string", "nullable": True},
                                                                  "c": {"type": "array", "items": {"type": "string", "enum": ["x"]}}},
              "additionalProperties": False}
    assert bridge.validate(schema, {"a": 1, "b": None, "c": ["x"]}, "result") is None
    for value, where in (({}, "result"), ({"a": True}, "result.a"), ({"a": 1, "b": 2}, "result.b"), ({"a": 1, "c": ["y"]}, "result.c[0]"),
                         ({"a": 1, "z": 1}, "result.z"), ([], "result")):
        assert where in (bridge.validate(schema, value, "result") or "")


def test_bridge_task_labels_round_trip(setup):
    data = json.loads(setup.data.read_text())
    data["tasks"][0].update(labels=["bug", "status/queue"], created="2026-11-01T10:00:00Z")
    setup.data.write_text(json.dumps(data))
    tracker = tracker_of(setup)
    assert tracker.task(1).labels == ("bug", "status/queue") and tracker.task(1).created == "2026-11-01T10:00:00Z"
    queued = {entry.task.number: entry.task for entry in tracker.queue() if entry.kind == "task"}
    assert queued[1].labels == ("bug", "status/queue") and queued[1].created == "2026-11-01T10:00:00Z"
    assert tracker.task(2).labels == () and tracker.task(2).created == ""      # an adapter that omits them: the defaults
    assert queued[2].labels == () and queued[2].created == ""


def test_bridge_task_without_counts(setup):
    task = tracker_of(setup).task(1)
    assert (task.open_blockers, task.blockers_total, task.subtasks) == (None, None, None)
    data = json.loads(setup.data.read_text())
    data["tasks"][0].update(open_blockers=1, blockers_total=2, subtasks=0)
    setup.data.write_text(json.dumps(data))
    task = tracker_of(setup).task(1)
    assert (task.open_blockers, task.blockers_total, task.subtasks) == (1, 2, 0)


def test_bridge_task_labels_of_a_wrong_type_are_invalid(setup):
    setup.wrapper(before='if (request.method === "tracker.task") { out({jsonrpc: "2.0", id: request.id, result: {number: 1, title: "t", state: "open", status: null, labels: "bug"}}); return true; }')
    with pytest.raises(TrackerError, match="labels") as caught:
        tracker_of(setup).task(1)
    assert caught.value.kind == "other"


def test_bridge_epic_members_round_trip(setup):
    data = json.loads(setup.data.read_text())
    data["tasks"][1].update(open_blockers=0, blockers_total=1, subtasks=0)
    setup.data.write_text(json.dumps(data))
    tracker = tracker_of(setup)
    members = tracker.epic_members("E1")
    assert [one.number for one in members] == [1, 2] and all(isinstance(one, Task) for one in members)
    assert (members[1].open_blockers, members[1].blockers_total, members[1].subtasks) == (0, 1, 0)
    assert (members[0].open_blockers, members[0].subtasks) == (None, None)       # an adapter that omits the counts
    tracker.close(2, "completed")
    assert [(one.number, one.state) for one in tracker.epic_members("E1")] == [(1, "open"), (2, "closed")]     # closed members are kept
    assert tracker.epic_members("nope") == []


def test_bridge_epic_keeps_labels(setup):
    data = json.loads(setup.data.read_text())
    data["epics"][0]["labels"] = ["qa", "status/queue"]
    setup.data.write_text(json.dumps(data))
    tracker = tracker_of(setup)
    assert tracker.epic("E1").labels == ("qa", "status/queue")
    assert [entry.epic.labels for entry in tracker.queue() if entry.kind == "epic"] == [("qa", "status/queue")]


def test_bridge_epic_labels_of_a_wrong_type_are_invalid(setup):
    setup.wrapper(before='if (request.method === "tracker.epic") { out({jsonrpc: "2.0", id: request.id, result: {id: "E1", title: "e", state: "open", status: null, labels: "qa"}}); return true; }')
    with pytest.raises(TrackerError, match="labels") as caught:
        tracker_of(setup).epic("E1")
    assert caught.value.kind == "other"


def test_bridge_forwards_find_marked():
    asked = []

    class Process:
        def call(self, port, method, params):
            asked.append((port, method, params))
            return [4, 9]

    proxy = bridge.TrackerProxy(Process(), {})
    assert proxy.find_marked("sp-marker") == [4, 9]
    assert asked == [("tracker", "find_marked", {"marker": "sp-marker"})]


def test_bridge_create_task_stores_labels(setup):
    tracker = tracker_of(setup)
    labeled, plain = tracker.create_task("part", "text", ("bug", "qa")), tracker.create_task("part", "text")
    assert tracker.task(labeled).labels == ("bug", "qa") and tracker.task(plain).labels == ()


def test_bridge_forwards_both(setup):
    tracker = tracker_of(setup)
    first, second = tracker.create_task("part", "text"), tracker.create_task("part", "text")
    assert first != second and (tracker.task(first).title, tracker.task(first).body) == ("part", "text")
    assert tracker.attach(7, first) is True and tracker.attach(7, first) is False
    assert setup.tasks()[first]["parent"] == 7
    with pytest.raises(TrackerError):
        tracker.attach(7, 999)


def test_bridge_attach_to_an_epic_by_its_string_id(setup):
    tracker = tracker_of(setup)
    made = tracker.create_task("part", "text")
    assert tracker.epic_of(made) is None
    assert tracker.attach("E1", made) is True and tracker.attach("E1", made) is False
    assert tracker.epic_of(made) == "E1" and made in [one.number for one in tracker.epic_members("E1")]
    with pytest.raises(TrackerError):
        tracker.attach("nope", made)


def test_guard_refuses_create_task_with_forbidden_word():
    written = []

    class Inner:
        def create_task(self, title, body, labels=()):
            written.append((title, body))
            return 1

    wrapped = guard.Tracker(Inner(), guard.Guard(lambda: ["forbidden"]))
    for title, body in (("a forbidden title", "b"), ("a", "a forbidden body")):
        with pytest.raises(guard.Forbidden):
            wrapped.create_task(title, body)
    assert written == []
    assert wrapped.create_task("clean", "clean") == 1


def test_the_read_only_probe_writes_neither():
    probe = trackers.ReadOnly(object())
    with pytest.raises(trackers.TrackerPluginError, match="read-only"):
        probe.create_task("a", "b")
    with pytest.raises(trackers.TrackerPluginError, match="read-only"):
        probe.attach(1, 2)
