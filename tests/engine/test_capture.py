"""The output capture (`python -m singlepane.engine.capture`): an agent with live-check values runs under it; it redacts the values
out of out.jsonl and err.txt line by line, and the death of the capture is not the end of the agent."""
import json
import os
import signal
import time

import pytest

from singlepane.engine import processes

SECRET = 'zq"7-secret'


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


@pytest.fixture
def setup(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    clock, made = Clock(), []

    def make(**options):
        found = processes.ProcessAgent("sh -c {prompt}", lambda lines: None, usage_of, state=tmp_path / "agents", clock=clock, **options)
        made.append(found)
        return found

    make.work, make.clock, make.tmp = work, clock, tmp_path
    yield make
    for found in made:
        for home in (tmp_path / "agents").glob("*"):
            info = json.loads((home / "agent.json").read_text())
            owned = processes.owned(info["run_token"])
            for fd in owned.fds:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            owned.close()


def usage_of(lines):
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and "usage" in event:
            return event["usage"]
    return None


def until(check, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if found := check():
            return found
        time.sleep(0.05)
    raise AssertionError("never happened")


def start(setup, adapter, script, env=None):
    return adapter.start("worker", "p:m", str(setup.work), script, handle="h", env=env or {"LC_TOKEN": SECRET})


def home(setup):
    return setup.tmp / "agents" / "h"


def test_capture_redacts_while_running(setup):
    adapter = setup()
    script = ('printf "%s\\n" "$LC_TOKEN"; printf "{\\"say\\": \\"zq\\\\\\"7-secret\\"}\\n"; echo "err $LC_TOKEN" >&2; '
              'echo \'{"usage": {"input": 3}}\'; printf partial-$LC_TOKEN; sleep 30')
    start(setup, adapter, script)
    out, err = home(setup) / "out.jsonl", home(setup) / "err.txt"
    until(lambda: "usage" in out.read_text() and "err" in err.read_text())
    assert adapter.poll("h") == "running"
    for text in (out.read_text(), err.read_text()):
        assert SECRET not in text and 'zq\\"7-secret' not in text and "partial" not in text     # the partial line is only in memory
    assert (home(setup) / "agent.json").exists() and SECRET not in (home(setup) / "agent.json").read_text()
    again = setup()                                       # the daemon was restarted meanwhile: the capture lives on
    assert again.poll("h") == "running"
    info = json.loads((home(setup) / "agent.json").read_text())
    for fd in processes.owned(info["run_token"]).fds:
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    until(lambda: again.poll("h") == "finished")
    done = again.result("h")
    assert done["usage"] == {"input": 3} and done["verdict"] == "failed"
    assert SECRET not in (out.read_text() + err.read_text()) and "partial-" in out.read_text()    # the end of the stream flushes the partial line, redacted


def kill_capture(setup):
    info = json.loads((home(setup) / "agent.json").read_text())
    os.kill(info["pid"], signal.SIGKILL)
    until(lambda: not processes.alive(info))
    return info


def lost(setup, script):
    adapter = setup()
    start(setup, adapter, script)
    until(lambda: (setup.work / "ready").exists())
    info = kill_capture(setup)
    assert not (home(setup) / "exit").exists()
    assert adapter.poll("h") == "running"                  # the leader is gone, its processes are not: no result, no cleanup
    assert not (home(setup) / "result.json").exists()
    return adapter, info


def finish(setup, adapter, info):
    setup.clock.now += 1000                               # past `daemon.stop_grace`: what ignored SIGTERM gets SIGKILL
    until(lambda: adapter.poll("h") == "finished")
    assert not processes.owned(info["run_token"]).fds
    done = adapter.result("h")
    assert done["verdict"] == "failed" and "the output capture ended before the agent" in done["data"]["reason"]


def test_capture_death_setsid_child(setup):
    adapter, info = lost(setup, "setsid sh -c 'touch ready; sleep 60' & sleep 60")
    finish(setup, adapter, info)


def test_capture_death_silent_child(setup):
    adapter, info = lost(setup, "touch ready; sleep 60")
    finish(setup, adapter, info)


def test_capture_death_child_ignores_sigpipe(setup):
    adapter, info = lost(setup, "touch ready; trap '' PIPE TERM; while :; do echo tick; sleep 0.1; done")
    finish(setup, adapter, info)
