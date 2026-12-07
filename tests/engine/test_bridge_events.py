"""Notifications and events through the bridge (C3, C4): the example adapter's notifier writes the items it is sent to a file and
can tap the first option; a `changed` event wakes the references it names or polls the repository it names."""
import json
import shutil
import threading
import time

import pytest

from singlepane.engine import bridge, daemon, inbox, notify
from singlepane.engine.ports import NotifyError
from singlepane.engine.refs import Ref
from tests.engine import test_daemon
from tests.engine.test_bridge import Setup
from tests.engine.test_bridge import setup as _setup  # noqa: F401  the fixture
from tests.engine.test_daemon import REPOSITORY, Machine

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed: the example adapter cannot run")
setup = _setup

ITEM = {"qid": "demo#5@abc", "ref": "demo#5", "title": "merge it?", "step": "owner yes on merge", "options": ["yes", "no"]}


def wait_for(condition, wait=5.0):
    end = time.time() + wait
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def notifier(setup, tap_user=None, owners=(7,)):
    """`telegram.via = "process:file"` with the example's notes in a file; the connected notifier, the answers it gave and the log."""
    setup.more["notes"] = str(setup.root / "notes.jsonl")
    if tap_user is not None:
        setup.more["tap_user"] = tap_user
    setup.extra = f'[telegram]\nvia = "process:file"\nowners = {json.dumps(list(owners))}\n'
    answers = []
    proxy = notify.connect(setup.load(), setup.logs.append, answer=lambda *args: answers.append(args) or "ok")
    return proxy, answers


def notes(setup):
    file = setup.root / "notes.jsonl"
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


# ---- the notifier

def test_via_a_process_sends_the_item_through_the_adapter(setup):
    proxy, _ = notifier(setup)
    assert isinstance(proxy, bridge.NotifyProxy)
    sent = proxy.send(ITEM, "http://page")
    assert notes(setup) == [{"item": ITEM, "open_url": "http://page"}] and sent == [{"chat": 7, "message": 1}]
    assert proxy.taps(1) == []
    assert proxy.close("demo#5@abc", sent, "answered") is None


def test_an_adapter_error_is_a_notify_error(setup):
    proxy, _ = notifier(setup)
    with pytest.raises(NotifyError):
        proxy.send({**ITEM, "title": "fail"}, "")


def test_an_item_with_a_forbidden_word_is_logged_and_not_sent(setup, tmp_path, monkeypatch):
    terms = tmp_path / "deny.txt"
    terms.write_text("quuxbert\n")
    monkeypatch.setenv("SINGLEPANE_DENY_TERMS", str(terms))
    proxy, _ = notifier(setup)
    assert proxy.send({**ITEM, "title": "about Quuxbert"}, "") == []
    assert notes(setup) == [] and any("forbidden" in line and "quuxbert" not in line.lower() for line in setup.logs)
    proxy.send({**ITEM, "options": ["yes", "quuxbert"]}, "")
    assert notes(setup) == []
    proxy.send(ITEM, "")
    assert len(notes(setup)) == 1


def test_a_notifier_that_cannot_start_is_a_notify_error(setup):
    setup.adapter["command"] = ["node", str(setup.root / "missing.js")]
    setup.adapter["timeout"] = 3
    with pytest.raises(NotifyError):
        notifier(setup)


def test_a_tap_of_an_owner_reaches_the_answer(setup):
    proxy, answers = notifier(setup, tap_user=7)
    proxy.send(ITEM, "")
    assert wait_for(lambda: answers) and answers == [("demo#5@abc", "yes", 7)]


def test_a_tap_of_a_user_who_is_no_owner_is_refused(setup):
    proxy, answers = notifier(setup, tap_user=99)
    proxy.send(ITEM, "")
    assert wait_for(lambda: any("refused" in line for line in setup.logs)) and answers == []


def test_the_daemon_answers_a_tap_through_answer_tap_and_the_inbox(tmp_path, monkeypatch, setup):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = Machine(tmp_path, "")
    setup.more.update({"notes": str(tmp_path / "notes.jsonl"), "tap_user": 7})
    setup.extra = '[telegram]\nvia = "process:file"\nowners = [7]\n[web]\napi_url = "https://x.example"\n'
    machine.engine_file.write_text(setup.toml())
    answered = []
    monkeypatch.setattr(inbox, "answer_qid", lambda engine, qid, option, text=None: answered.append((qid, option)))
    found = daemon.Daemon(machine.machine, state=machine.state, connect=machine.connect, step=machine.step, pool=test_daemon.Inline(),
                          clock=lambda: machine.time, now=lambda: machine.clock_now, log=setup.logs.append)
    found.connect_notifier()
    assert found.tapped
    found.notifier.send(ITEM, "")
    assert wait_for(lambda: answered) and answered == [("demo#5@abc", "yes")]


def test_a_notifier_that_fails_to_start_is_logged_and_the_daemon_goes_on(tmp_path, monkeypatch, setup):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = Machine(tmp_path, "")
    setup.adapter["command"] = ["node", str(tmp_path / "missing.js")]
    setup.adapter["timeout"] = 3
    setup.extra = '[telegram]\nvia = "process:file"\nowners = [7]\n[web]\napi_url = "https://x.example"\n'
    machine.engine_file.write_text(setup.toml())
    found = daemon.Daemon(machine.machine, state=machine.state, connect=machine.connect, step=machine.step, pool=test_daemon.Inline(),
                          clock=lambda: machine.time, now=lambda: machine.clock_now, log=setup.logs.append)
    found.connect_notifier()
    assert not found.tapped and any("notifications" in line for line in setup.logs)
    found.tick()


# ---- the events

def emitting(setup):
    """The wrapper's `before`: a message in `emit.json` is sent (once) as an event before the request is served."""
    return (f'const e = {json.dumps(str(setup.root / "emit.json"))};'
            ' if (fs.existsSync(e)) { const m = JSON.parse(fs.readFileSync(e)); fs.unlinkSync(e); out(Object.assign({jsonrpc: "2.0"}, m)); }')


@pytest.fixture
def served(tmp_path, monkeypatch, setup):
    """A daemon over the fake tracker, and the example adapter's process for `demo` (the process that may say `changed`)."""
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = Machine(tmp_path, "")
    setup.wrapper(before=emitting(setup))
    setup.extra = "[queue]\nparallel = 3\n[daemon]\nsafety_interval = 100000000\npoll_interval = 1000\n"
    machine.engine_file.write_text(setup.toml())
    machine.tracker.add(12, status="taken")
    found = daemon.Daemon(machine.machine, state=machine.state, connect=machine.connect, step=machine.step, pool=test_daemon.Inline(),
                          clock=lambda: machine.time, now=lambda: machine.clock_now, log=setup.logs.append)
    process = bridge.process_for(found.loaded, "file", REPOSITORY)

    def emit(message, via="queue"):
        (setup.root / "emit.json").write_text(json.dumps(message))
        process.call("tracker", via, {})
        assert wait_for(lambda: not process.events.empty())

    found.machine, found.emit, found.setup = machine, emit, setup
    return found


def test_changed_refs_wake_an_unknown_reference_at_the_next_tick_with_the_adapter_as_reason(served):
    served.emit({"method": "changed", "params": {"refs": [f"{REPOSITORY}#12"]}})
    served.read_adapter_events()
    assert f"{REPOSITORY}#12" in served.known and served.woken[f"{REPOSITORY}#12"] == "adapter file"


def test_changed_refs_reopen_an_ended_reference(served):
    reference = f"{REPOSITORY}#12"
    served.add(Ref(REPOSITORY, "task", "12", ""), "test")
    served.known[reference].ended = True
    served.emit({"method": "changed", "params": {"refs": [reference]}})
    served.read_adapter_events()
    assert served.known[reference].ended is False and served.woken[reference] == "adapter file"


def test_a_tick_steps_the_reference_a_changed_event_named(served):
    served.emit({"method": "changed", "params": {"refs": [f"{REPOSITORY}#12"]}})
    served.tick()
    assert 12 in served.machine.calls


def test_a_repository_event_polls_that_repository_at_the_next_tick_once(served, monkeypatch):
    polled = []
    real = served.poll_repository
    monkeypatch.setattr(served, "poll_repository", lambda repository, engine: (polled.append(repository), real(repository, engine))[1])
    served.tick()
    assert polled == [REPOSITORY]
    served.tick()
    assert polled == [REPOSITORY]               # its interval has not passed
    served.emit({"method": "changed", "params": {"repository": REPOSITORY}})
    served.tick()
    assert polled == [REPOSITORY, REPOSITORY]
    served.tick()
    assert polled == [REPOSITORY, REPOSITORY]


def test_a_reference_of_another_repository_is_dropped_and_logged(served):
    served.emit({"method": "changed", "params": {"refs": ["other#3", f"{REPOSITORY}#12"]}})
    served.read_adapter_events()
    assert "other#3" not in served.known and f"{REPOSITORY}#12" in served.known
    assert any("other#3" in line and "dropped" in line for line in served.setup.logs)


def test_a_repository_the_process_does_not_serve_is_not_polled(served, monkeypatch):
    served.tick()
    polled = []
    monkeypatch.setattr(served, "poll_repository", lambda repository, engine: polled.append(repository))
    served.emit({"method": "changed", "params": {"repository": "other"}})
    served.tick()
    assert polled == [] and any("other" in line and "dropped" in line for line in served.setup.logs)
