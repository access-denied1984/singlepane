"""A daemon stopped for good leaves nothing running: after `daemon.orphan_grace` without a daemon the runs are stopped (by the watcher the
daemon starts, or by the next daemon start) and each journal gets the entry a Stop writes, from the engine, naming the reason."""
import json
import os
import re
import signal
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from tests.engine.test_daemon import REF1, REPOSITORY, machine, stopping_machine  # noqa: F401  (fixture)
from vataga import shipped
from vataga.engine import orphans, processes, run, settings

ROOT = Path(__file__).resolve().parents[2]


def stops(machine):
    return [e for e in machine.journal(1).read() if e.get("action") == "stop"]


def gone_daemon(machine, seconds, **options):
    """A task whose worker runs; its daemon ticks once and is gone `seconds` before a new one is made."""
    found, _ = stopping_machine(machine)
    found.tick()
    machine.time += seconds
    return machine.daemon(**options)


def test_restart_within_grace_recovers(machine):
    fresh = gone_daemon(machine, 599)
    fresh.tick()
    fresh.watch_agents()
    assert machine.agent.stops == []
    assert stops(machine) == [] and run.stopping_of(machine.journal(1).read()) is None
    assert [h["handle"] for h in run.running_handles(machine.journal(1).read())] == ["agent-1"]       # recovered as today


def test_daemon_gone_longer_than_grace_stops_runs(machine):
    fresh = gone_daemon(machine, 601)
    fresh.tick()
    assert machine.agent.stops == [("agent-1", False)]
    assert len(stops(machine)) == 1


def test_entry_names_daemon_gone(machine):
    fresh = gone_daemon(machine, 601)
    fresh.tick()
    [entry] = stops(machine)
    assert entry["source"] == "engine" and entry["reason"] == "daemon gone" and entry["aborted"] == ["worker"]
    [intent] = [e for e in machine.journal(1).read() if "stopping" in e]
    assert intent["source"] == "engine" and intent["reason"] == "daemon gone"


def test_zero_grace_stops_at_once(machine):
    machine.set("[queue]\nparallel = 1\n[daemon]\norphan_grace = 0\n")
    fresh = gone_daemon(machine, 0)
    fresh.tick()
    assert [e["reason"] for e in stops(machine)] == ["daemon gone"]


def test_a_first_start_stops_nothing(machine):
    machine.tracker.add(1)
    machine.set("[queue]\nparallel = 1\n[daemon]\norphan_grace = 0\n")
    machine.daemon().tick()
    assert machine.agent.stops == [] and stops(machine) == []


def test_setting_documented():
    loaded = settings.load(None, None, shipped=shipped.DIR)
    assert loaded.value("daemon.orphan_grace") == 600
    assert re.search(r"^\| `daemon\.orphan_grace` \| 600 \|", (ROOT / "docs" / "engine-trackers.md").read_text(), re.M)
    assert "daemon.orphan_grace" in (ROOT / "docs" / "engine-settings.md").read_text()
    assert "orphan_grace" in (ROOT / "vataga" / "shipped" / "defaults.toml").read_text()


# ---- the watcher: the processes, apart from any daemon

@pytest.fixture
def run_of(tmp_path):
    """A real run under the process adapter, in a temporary state."""
    adapter = processes.ProcessAgent("sh -c {prompt}", lambda lines: None, state=tmp_path / "agents")
    work = tmp_path / "work"
    work.mkdir()
    adapter.start("worker", "m", work, "sleep 60", handle="h")
    time.sleep(0.3)
    yield adapter, tmp_path
    info = json.loads((tmp_path / "agents" / "h" / "agent.json").read_text())
    found = processes.owned(info["run_token"])
    for fd in found.fds:
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    found.close()


def beat_at(directory, when):
    directory.mkdir(parents=True, exist_ok=True)
    orphans.beat(directory, lambda: when)


def watch(tmp_path, grace, now):
    return orphans.watch_once(tmp_path / "daemon", [tmp_path / "agents"], grace, 1, lambda: now, lambda seconds: None)


def test_watcher_stops_runs_after_the_grace(run_of):
    adapter, tmp = run_of
    beat_at(tmp / "daemon", 1000.0)
    assert watch(tmp, 600, 1500.0) is False and adapter.poll("h") == "running"          # inside the grace: nothing
    assert watch(tmp, 600, 1700.0) is True
    assert not processes.owned(json.loads((tmp / "agents" / "h" / "agent.json").read_text())["run_token"]).fds


def test_watcher_leaves_runs_of_a_live_daemon(run_of):
    adapter, tmp = run_of
    beat_at(tmp / "daemon", 1000.0)
    with orphans.held(tmp / "daemon") as free:
        assert free
        assert watch(tmp, 0, 5000.0) is False and adapter.poll("h") == "running"


def test_runs_started_after_the_start_are_not_stopped(machine):
    """A task busy at the first watch has its worker started by this daemon: it is not an orphan when the watch gets to it."""
    machine.set("[queue]\nparallel = 2\n")
    fresh = gone_daemon(machine, 601)
    fresh.tick()
    machine.tracker.add(2)
    machine.time += 120
    pending = Future()
    fresh.busy["demo#2"] = pending
    fresh.tick()                                            # the task is busy at this watch: skipped
    assert "demo#2" in fresh.known
    pending.set_result(None)
    machine.journal(2).append({"started": "worker", "handle": "agent-2", "source": "engine"})
    machine.agent.state["agent-2"] = "running"
    fresh.tick()
    fresh.tick()
    assert [e for e in machine.journal(2).read() if "stopping" in e or e.get("action") == "stop"] == []
    assert len(stops(machine)) == 1 and machine.agent.stops == [("agent-1", False)]


def test_watcher_is_not_an_old_process(tmp_path, monkeypatch):
    """The watcher lives in the service cgroup without a run token; it must not keep a handle made before tokens `unknown`."""
    env = {**os.environ, processes.WATCHER_ENV: "1"}
    env.pop(processes.TOKEN_ENV, None)
    watcher = __import__("subprocess").Popen(["sleep", "30"], env=env)
    plain_env = {k: v for k, v in os.environ.items() if k not in (processes.TOKEN_ENV, processes.WATCHER_ENV)}
    plain = __import__("subprocess").Popen(["sleep", "30"], env=plain_env)
    try:
        time.sleep(0.2)
        monkeypatch.setattr(processes, "service_procs", lambda: [watcher.pid])
        assert processes.old_processes_alive() is False
        assert processes.stop_old({"pid": None}) == "gone"
        monkeypatch.setattr(processes, "service_procs", lambda: [watcher.pid, plain.pid])
        assert processes.old_processes_alive() is True
    finally:
        watcher.kill(); plain.kill()
        watcher.wait(); plain.wait()


def test_spawn_marks_the_watcher(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(orphans.subprocess, "Popen", lambda command, **kw: seen.update(kw))
    orphans.spawn(tmp_path / "machine.toml")
    assert seen["env"][processes.WATCHER_ENV] == "1" and seen["start_new_session"] is True
