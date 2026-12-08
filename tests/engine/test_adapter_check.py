"""`engine adapter check` (singlepane/engine/adapter_check.py): the example adapter (examples/adapters/file-tracker) is the subject."""
import json
import shutil

import pytest

from singlepane import cli
from singlepane.engine import adapter_check, bridge, settings, trackers
from tests.engine.test_bridge import DATA, Setup

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed: the example adapter cannot run")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    monkeypatch.setattr(bridge, "LOG", lambda line: None)
    found = Setup(tmp_path)
    found.adapter["sandboxes"] = ["demo"]
    yield found
    bridge.stop_all()


def outcomes(lines):
    return {(one.port, one.method): one.outcome for one in lines}


def run_check(setup, *extra):
    (setup.root / "engine.toml").write_text(setup.toml())
    return cli.main(["--config", str(setup.root / "machine.toml"), "engine", "adapter", "check", "file", "--repository", "demo", *extra])


def check(setup, task=None, pr=None, write=False):
    return adapter_check.check(setup.load(), "file", "demo", task, pr, write)


def test_every_read_method_of_the_example_passes(setup):
    data = json.loads(setup.data.read_text())
    data["mentions"][0]["body"] = "hey @adapter-check look"      # the login the check reads mentions of when there is no code host to ask
    setup.data.write_text(json.dumps(data))
    found = outcomes(check(setup, task=1))
    assert found[("tracker", "task")] == "passed"
    assert all(found[("tracker", name)] == "passed" for name in ("queue", "blockers", "closing_reference", "epic", "epic_tasks", "epic_of",
                                                                  "blocking", "mentions", "mention"))
    assert "failed" not in found.values()


def test_a_method_whose_object_is_absent_is_not_exercised(setup):
    setup.data.write_text(json.dumps({"tasks": [{**DATA["tasks"][3], "epic": None}], "epics": [], "mentions": []}))
    found = outcomes(check(setup, task=7))
    assert found[("tracker", "task")] == "passed" and found[("tracker", "epic_of")] == "passed"
    assert found[("tracker", "epic")] == found[("tracker", "epic_tasks")] == found[("tracker", "mention")] == "not exercised"


def test_a_wrong_nested_type_fails_naming_the_path_and_the_command_exits_1(setup, capsys):
    setup.wrapper(before='''if (request.method === "tracker.task") { out({jsonrpc: "2.0", id: request.id, result: {number: "x", title: "t", state: "open", status: null}}); return true; }''')
    lines = check(setup, task=1)
    failed = [one for one in lines if one.outcome == "failed"]
    assert [(one.port, one.method) for one in failed] == [("tracker", "task")] and "result.number" in failed[0].detail
    assert run_check(setup, "--task", "1") == 1
    assert "failed" in capsys.readouterr().out


def test_the_command_prints_a_line_per_check_and_exits_0_when_none_failed(setup, capsys):
    assert run_check(setup, "--task", "1") == 0
    assert "tracker.task: passed" in capsys.readouterr().out


@pytest.mark.parametrize("what", ["not-a-sandbox", "no-task", "bad-event"])
def test_write_is_refused_before_any_call(setup, what, capsys, monkeypatch):
    if what == "not-a-sandbox":
        setup.adapter["sandboxes"] = ["other"]
    if what == "bad-event":
        setup.adapter["check_event"] = "nowhere"
    calls = []
    monkeypatch.setattr(bridge.Process, "call", lambda self, *a: calls.append(a))
    args = ["--write"] + ([] if what == "no-task" else ["--task", "1"])
    assert run_check(setup, *args) == 2
    assert calls == [] and "refused" in capsys.readouterr().err


def test_write_in_a_sandbox_makes_a_child_sets_its_status_and_closes_it(setup):
    lines = check(setup, task=1, write=True)
    found = outcomes(lines)
    assert [found[("tracker", name)] for name in ("split", "set_status", "close")] == ["passed"] * 3
    children = [one for one in setup.tasks().values() if one.get("parent") == 1]
    assert len(children) == 1 and children[0]["title"].startswith("adapter check ")
    assert children[0]["state"] == "closed"
    assert "failed" not in found.values()


def test_adapter_check_covers_blocker_writes(setup):
    found = outcomes(check(setup, task=1, write=True))
    assert [found[("tracker", name)] for name in ("add_blocker", "blocking")] == ["passed"] * 2
    child = max(setup.tasks())
    assert setup.tasks()[child]["blockers"] == [1]


def test_a_blocker_that_is_not_read_back_fails_the_check(setup):
    setup.wrapper(before='''if (request.method === "tracker.add_blocker") { out({jsonrpc: "2.0", id: request.id, result: true}); return true; }''')
    found = {one.method: one for one in check(setup, task=1, write=True)}
    assert found["add_blocker"].outcome == "failed" and "read back" in found["add_blocker"].detail


def test_the_status_is_read_back_as_the_mapped_status(setup):
    setup.wrapper(before='''if (request.method === "tracker.set_status") { out({jsonrpc: "2.0", id: request.id, result: true}); return true; }''')
    found = {(one.method): one for one in check(setup, task=1, write=True)}
    assert found["set_status"].outcome == "failed" and "taken" in found["set_status"].detail


def test_split_returning_no_child_fails_and_the_later_steps_are_not_exercised(setup):
    setup.wrapper(before='''if (request.method === "tracker.split") { out({jsonrpc: "2.0", id: request.id, result: []}); return true; }''')
    found = {one.method: one.outcome for one in check(setup, task=1, write=True)}
    assert (found["split"], found["set_status"], found["close"]) == ("failed", "not exercised", "not exercised")


def test_a_failing_close_names_the_child(setup):
    setup.wrapper(before='''if (request.method === "tracker.close") { out({jsonrpc: "2.0", id: request.id, error: {message: "no way", data: {kind: "other"}}}); return true; }''')
    found = {one.method: one for one in check(setup, task=1, write=True)}
    child = max(setup.tasks())
    assert found["close"].outcome == "failed" and f"#{child}" in found["close"].detail


def test_no_code_host_write_is_called(setup, monkeypatch):
    setup.repository += 'code_host = "process:file"\n'
    called = []

    class Host:
        def __getattr__(self, name):
            if name in ("open_pr", "edit_pr", "merge", "retarget", "post_review", "reply", "resolve"):
                def boom(*a, **k):
                    called.append(name)
                    raise AssertionError(name)
                return boom
            return lambda *a, **k: None

        def supports(self):
            return frozenset()

    monkeypatch.setattr(trackers, "connect_host", lambda *a: Host())
    check(setup, task=1, write=True)
    assert called == []


def test_host_reads_use_the_first_open_pr_and_skip_what_the_adapter_does_not_list(setup, monkeypatch):
    from singlepane.engine.ports import Pr

    class Host:
        def supports(self):
            return frozenset({"me", "default_branch", "open_prs", "pr", "branch_head"})

        me = lambda self: "bot"
        default_branch = lambda self: "main"
        open_prs = lambda self: [Pr(5, "open", "abc", "main", "feat")]
        pr = lambda self, number: Pr(number, "open", "abc", "main", "feat")
        branch_head = lambda self, branch: "abc"

    setup.repository += 'code_host = "process:file"\n'
    monkeypatch.setattr(trackers, "connect_host", lambda *a: Host())
    found = outcomes(check(setup, task=1))
    assert [found[("host", name)] for name in ("me", "open_prs", "pr", "branch_head")] == ["passed"] * 4
    assert found[("host", "threads")] == "not exercised"


def test_notify_is_read_and_with_write_one_item_is_sent(setup):
    notes = setup.root / "notes.txt"
    setup.more["notes"] = str(notes)
    loaded = setup.load()
    loaded.values["telegram.via"] = ("process:file", "machine")
    found = outcomes(adapter_check.check(loaded, "file", "demo", 1, None, True))
    assert found[("notify", "taps")] == found[("notify", "send")] == "passed"
    assert len(notes.read_text().splitlines()) == 1


def test_adapter_check_reads_epic_members(setup):
    found = outcomes(check(setup, task=1))
    assert found[("tracker", "epic_members")] == "passed"
    setup.data.write_text(json.dumps({"tasks": [{**DATA["tasks"][3], "epic": None}], "epics": [], "mentions": []}))
    assert outcomes(check(setup, task=7))[("tracker", "epic_members")] == "not exercised"
