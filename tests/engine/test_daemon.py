"""`engine daemon`: the queue, the changes that wake one task, the modes, and the give-up after N failures of one step.

The outside is fakes (a tracker with a task list, an agent whose processes the test ends); the steps are a script that
writes the journal the way `run.step` does; the journal is a real one in a temporary folder.
"""
from vataga import shipped
import fcntl
import json
import itertools
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.engine.numbered import Numbered, read_queue
from tests.engine.pr_comments_trim import trimmed
from vataga import cli
from vataga.engine import daemon, inbox, queue_tree, run, settings, store, works_on
from vataga.engine.agent import FINISHED, RUNNING, UNKNOWN
from vataga.engine.decisions import End, Wait, Step
from vataga.engine.journal import Journal
from vataga.engine.refs import Ref
from vataga.engine.ports import Facts, QueueEntry, Task
from vataga.engine.run import Outcome

REPOSITORY = "demo"
REF1 = Ref(REPOSITORY, "task", "1", "")


class Inline:
    """A pool that runs a step at once, in the caller."""

    def submit(self, function, *args):
        from concurrent.futures import Future
        future = Future()
        try:
            future.set_result(function(*args))
        except BaseException as error:      # the future carries it, as a thread pool's does
            future.set_exception(error)
        return future


class Held:
    """A pool that keeps each step running until the test lets it end."""

    def __init__(self):
        self.waiting = []

    def submit(self, function, *args):
        from concurrent.futures import Future
        future = Future()
        self.waiting.append((future, function, args))
        return future

    def release(self):
        waiting, self.waiting = self.waiting, []
        for future, function, args in waiting:
            future.set_result(function(*args))


class FakeCheckout:
    """The checkout the daemon runs from: its commit, and an update that may be refused."""

    def __init__(self, head="c1"):
        self.commit, self.refused, self.updates = head, None, []

    def head(self):
        return self.commit

    def update(self, remote, base):
        self.updates.append((remote, base))
        if self.refused:
            raise daemon.CannotUpdate(self.refused)


class FakeAgent:
    def __init__(self):
        self.state, self.stops, self.answers = {}, [], {}
        self.scrubs, self.scrubbing, self.pending = [], True, []

    def poll(self, handle):
        return self.state.get(handle, UNKNOWN)

    def stop(self, handle, force=False):
        """What `stop` answers is the test's: `answers[handle]` (a list, the last one stays), `gone` by default; every call is kept."""
        self.stops.append((handle, force))
        answers = self.answers.get(handle, ["gone"])
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def scrub(self, handle, hidden=None):
        """True when the folder of `handle` is scrubbed: `scrubbing` is False until the test lets it; every call is kept."""
        self.scrubs.append((handle, hidden))
        return self.scrubbing

    def pending_scrubs(self):
        return list(self.pending)


class FakeTracker(Numbered):
    def __init__(self):
        self.tasks = {}                 # number -> Task
        self.blocks = {}                # number -> the numbers that block it
        self.members = {}               # epic number -> the numbers of its tasks

    def add(self, number, status="queue", state="open"):
        self.tasks[number] = Task(number, f"task {number}", state, status, f"https://t/{number}", "")

    def task(self, number):
        return self.tasks[number]

    def queue_candidates(self):
        return [t for t in self.tasks.values() if t.state == "open" and t.status == "queue"]

    def blockers(self, number):
        return [b for b in self.blocks.get(number, []) if self.tasks[b].state == "open"]

    def epic_tasks(self, number):
        return self.members.get(number, [])

    def mentions(self, me, since):
        return []


class FakeHost:
    heads = {}                          # branch -> head, for the branches a test moves

    def pr_for_branch(self, branch): return None
    def branch_head(self, branch): return self.heads.get(branch)
    def default_branch(self): return "main"
    def me(self): return "me"
    def checks(self, head): return "none"
    def open_prs(self): return []
    def me(self): return "me"
    def threads(self, pr): return []


class FakeGit:
    ahead = 0

    def branch(self, task): return f"feat/sp-{task.number}/x"
    def base_ahead(self, branch, base=None, *_): return self.ahead
    def commit(self, branch): return None
    def conflict(self, branch): return False


class Machine:
    """A temporary machine: its machine.toml, its engine.toml, the daemon's state and the world the fakes share."""

    def __init__(self, root, engine_toml=""):
        self.root, self.state = root, root / "state"
        self.machine = root / "machine.toml"
        self.machine.write_text("")
        self.engine_file = root / "engine.toml"
        self.set(engine_toml)
        self.tracker, self.agent, self.host, self.git = FakeTracker(), FakeAgent(), FakeHost(), FakeGit()
        self.calls, self.time = [], 1000.0
        self.clock_now = datetime(2026, 12, 4, 12, 0)
        self.behaviour = self.script
        self.refs, self.by_ref = [], None       # the references stepped; a behaviour of the whole reference, when a test has one
        self.engines = []                       # the engine each step was given

    def set(self, text):
        self.engine_file.write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:acme/demo"\n' + text)
        stamp = os.stat(self.engine_file).st_mtime_ns + 10 ** 9      # a rewrite within one clock tick still shows
        os.utime(self.engine_file, ns=(stamp, stamp))

    def connect(self, loaded, repository):
        return run.Engine(loaded, repository, self.tracker, self.host, self.git, self.agent, state=self.state)

    def step(self, engine, ref):
        number = int(ref.id)
        self.calls.append(number)
        self.refs.append(ref.text())
        self.engines.append(engine)
        return self.by_ref(engine, ref) if self.by_ref else self.behaviour(engine, number)

    def script(self, engine, number):
        """A task: a worker agent starts, runs, is recorded `done`; then the owner is waited for."""
        journal = Journal(engine.repository, number, engine.state)
        entries = journal.read()
        begun = run.unfinished(entries)
        if ("worker", "") in begun:
            handle = begun[("worker", "")][-1]["handle"]
            if self.agent.poll(handle) == RUNNING:
                return Outcome(Wait("worker"), None, f"agent {handle} is running")
            journal.append({"step": "worker", "result": "done", "head": "h1", "source": "role"})
            return Outcome(Step("worker"), "done")
        if any(e.get("step") == "worker" for e in entries):
            return Outcome(Wait("owner yes on merge"))
        handle = f"agent-{number}"
        journal.append({"started": "worker", "handle": handle, "source": "engine"})
        self.agent.state[handle] = RUNNING
        return Outcome(Step("worker"), "started")

    def daemon(self, **options):
        options.setdefault("pool", Inline())
        found = daemon.Daemon(self.machine, state=self.state, connect=self.connect, step=self.step,
                              clock=lambda: self.time, now=lambda: self.clock_now, log=lambda text: None, **options)
        return found

    def journal(self, number):
        return Journal(REPOSITORY, number, self.state)

    def finish(self, number):
        self.agent.state[f"agent-{number}"] = FINISHED


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    return Machine(tmp_path, "[queue]\nparallel = 1\n")


# ---- the queue: parallel

def test_two_queued_tasks_with_parallel_one_the_second_starts_after_the_first_ends(machine):
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1]                     # the first one runs; the second waits for the slot
    found.tick()
    found.tick()
    assert machine.calls == [1]
    machine.finish(1)
    found.tick()                                    # the agent exit wakes task 1: it is recorded, then it waits for the owner
    assert machine.calls == [1, 1, 1, 2]            # task 1 left the slot: task 2 starts
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["worker"]


def test_parallel_two_starts_both_at_once(machine):
    machine.set("[queue]\nparallel = 2\n")
    machine.tracker.add(1)
    machine.tracker.add(2)
    machine.tracker.add(3)
    machine.daemon().tick()
    assert machine.calls == [1, 2]


def test_the_queue_goes_in_the_owners_order(machine):
    machine.set('[queue]\nparallel = 1\norder = ["demo#3", "demo#1"]\n')
    for number in (1, 2, 3):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [3]
    assert found.order() == ["demo#3", "demo#1", "demo#2"]      # the listed ones first, the rest as the tracker gives them


def test_a_task_already_begun_goes_before_a_queued_one_whatever_the_order(machine):
    machine.set("[queue]\nparallel = 1\n")
    for number in (1, 2):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()                                    # task 1 runs
    machine.finish(1)
    machine.set('[queue]\nparallel = 1\norder = ["demo#2", "demo#1"]\n')
    found.tick()
    assert machine.calls[:3] == [1, 1, 1]           # it is finished before the owner's first queued one is started
    assert machine.calls[3] == 2


# ---- the queue: modes

def test_pause_starts_nothing_new(machine):
    machine.set('[queue]\nmode = "pause"\n')
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    found.tick()
    assert machine.calls == []
    machine.set('[queue]\nmode = "always"\n')
    found.tick()
    assert machine.calls == [1]


def test_pause_lets_a_running_task_finish_its_step_and_no_more(machine):
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()                                    # the worker agent runs
    machine.set('[queue]\nmode = "pause"\n')
    found.tick()
    assert machine.calls == [1]                     # the settings changed; the agent runs on, nothing is touched
    machine.finish(1)
    found.tick()
    assert machine.calls == [1, 1]                  # its step is finished and recorded ...
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["worker"]
    found.tick()
    assert machine.calls == [1, 1]                  # ... and the next step is not begun
    machine.set('[queue]\nmode = "always"\n')
    found.tick()
    assert machine.calls == [1, 1, 1]


@pytest.mark.parametrize("hour, started", [(23, True), (3, True), (12, False)])
def test_schedule_starts_work_only_inside_a_window(machine, hour, started):
    machine.set('[queue]\nmode = "schedule"\nschedule = ["22:00-07:00"]\n')
    machine.clock_now = datetime(2026, 12, 4, hour, 30)
    machine.tracker.add(1)
    machine.daemon().tick()
    assert (machine.calls == [1]) is started


def test_a_schedule_window_must_be_hours_and_minutes(machine):
    machine.set('[queue]\nschedule = ["night"]\n')
    with pytest.raises(settings.SettingsError, match="schedule"):
        settings.load(None, machine.machine, shipped=shipped.DIR)


# ---- the changes that wake a task

def test_a_poll_wakes_only_the_task_that_changed(machine):
    machine.set("[queue]\nparallel = 3\n[daemon]\nsafety_interval = 100000000\n")
    for number in (1, 2):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    machine.finish(2)
    found.tick()
    before = list(machine.calls)
    found.tick()
    assert machine.calls == before                  # nothing changed: no step
    machine.time += 10 ** 6
    found.tick()
    assert machine.calls == before                  # a poll that finds the same facts wakes nobody
    machine.tracker.add(2, status="blocked")        # task 2's status changes on GitHub
    machine.time += 10 ** 6
    found.tick()
    assert machine.calls == before + [2]


def test_a_base_that_moved_wakes_the_task(machine):
    machine.set("[queue]\nparallel = 3\n[daemon]\nsafety_interval = 100000000\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()
    before = list(machine.calls)
    machine.time += 10 ** 6
    found.tick()
    assert machine.calls == before                  # nothing moved
    machine.git.ahead = 1                           # the base got a commit the branch has not
    machine.time += 10 ** 6
    found.tick()
    assert machine.calls == before + [1]


def test_the_poll_waits_for_its_interval(machine):
    machine.set("[queue]\nparallel = 2\n[daemon]\npoll_interval = 60\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.tracker.add(2)
    machine.time += 59
    found.tick()
    assert machine.calls == [1]                     # the new task is not seen yet
    machine.time += 2
    found.tick()
    assert machine.calls == [1, 2]


def test_an_agent_that_exits_wakes_its_task(machine):
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1]
    machine.finish(1)
    found.tick()
    assert machine.calls[1] == 1 and machine.journal(1).read()[-1]["step"] == "worker"


def test_an_inbox_answer_signals_the_daemon_which_wakes_that_task_only(machine):
    machine.set("[queue]\nparallel = 3\n")
    for number in (1, 2):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    machine.finish(2)
    found.tick()
    before = list(machine.calls)
    daemon.wake(machine.state, f"{REPOSITORY}#2")
    found.tick()
    assert machine.calls == before + [2]
    found.tick()
    assert machine.calls == before + [2]            # the signal is used once


def test_a_changed_settings_file_wakes_the_tasks_with_the_new_settings(machine):
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()
    before = len(machine.calls)
    machine.set("[queue]\nparallel = 5\n")
    found.tick()
    assert len(machine.calls) == before + 1 and found.loaded.value("queue.parallel") == 5


def test_broken_settings_keep_the_old_ones_and_are_logged(machine):
    machine.tracker.add(1)
    lines = []
    found = machine.daemon()
    found.log = lines.append
    found.tick()
    machine.set("[queue]\nparallel = 0\n")
    found.tick()
    assert found.loaded.value("queue.parallel") == 1 and any("parallel" in line for line in lines)


def test_the_safety_pass_wakes_every_task_after_its_interval(machine):
    machine.set("[queue]\nparallel = 2\n[daemon]\nsafety_interval = 600\n")
    for number in (1, 2):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    machine.finish(2)
    found.tick()
    before = list(machine.calls)
    machine.time += 599
    found.tick()
    assert machine.calls == before
    machine.time += 2
    found.tick()
    assert sorted(machine.calls[len(before):]) == [1, 2]


# ---- failing the same step again and again

def failing(machine, kind):
    def behaviour(engine, number):
        journal = Journal(engine.repository, number, engine.state)
        journal.append({"started": "merge", "source": "engine"})
        if kind == "raise":
            raise OSError("GitHub is down")
        journal.append({"aborted": "merge", "reason": "the head moved", "source": "engine"})
        return Outcome(Step("merge"), None, "the head moved")
    machine.behaviour = behaviour


@pytest.mark.parametrize("kind", ["aborted", "raise"])
def test_the_same_step_failing_n_times_is_an_inbox_entry_not_a_retry_loop(machine, kind):
    machine.set("[daemon]\nfailures = 3\n")
    machine.tracker.add(1)
    failing(machine, kind)
    found = machine.daemon()
    for _ in range(10):
        found.tick()
        machine.time += 61                          # a failed step is tried again at the next poll
    assert machine.calls == [1, 1, 1]
    asked = inbox.open_ask(machine.journal(1).read())
    assert asked["asked"] == "merge: gave up" and asked["source"] == "daemon" and asked["reason"]
    machine.time += 10 ** 6
    found.tick()                                    # not even a poll or a safety pass makes it try again
    assert machine.calls == [1, 1, 1]


def test_the_entry_offers_retry_and_stop_and_a_retry_answer_lets_the_daemon_go_on(machine):
    machine.set("[daemon]\nfailures = 2\n")
    machine.tracker.add(1)
    failing(machine, "aborted")
    found = machine.daemon()
    for _ in range(5):
        found.tick()
        machine.time += 61
    engine = machine.connect(found.loaded, REPOSITORY)
    item = inbox.find(engine, REF1)
    assert item.step == "merge: gave up" and item.options == ["retry", "stop"]
    machine.behaviour = machine.script
    inbox.record(engine, REF1, "retry")
    daemon.wake(machine.state, f"{REPOSITORY}#1")
    found.tick()
    assert machine.calls[-1] == 1 and len(machine.calls) == 3


def test_a_success_between_failures_starts_the_count_again(machine):
    entries = [{"aborted": "merge"}, {"step": "merge", "result": "ok"}, {"aborted": "merge"}, {"started": "merge"}]
    assert daemon.failures(entries, "merge") == 1
    assert daemon.failures(entries + [{"error": "merge"}], "merge") == 2
    assert daemon.failures(entries + [{"step": "merge", "result": "failed"}], "merge") == 2
    assert daemon.failures(entries + [{"step": "x", "result": "answer", "source": "owner"}], "merge") == 0


def test_one_task_failing_does_not_stop_the_others(machine):
    machine.set("[queue]\nparallel = 2\n[daemon]\nfailures = 2\n")
    for number in (1, 2):
        machine.tracker.add(number)
    broken = machine.script

    def behaviour(engine, number):
        if number == 1:
            raise OSError("down")
        return broken(engine, number)
    machine.behaviour = behaviour
    found = machine.daemon()
    for _ in range(4):
        found.tick()
        machine.time += 61
    assert 2 in machine.calls and machine.journal(2).read()


# ---- the commands

def test_the_unit_runs_the_daemon_of_this_machines_settings():
    text = daemon.unit_text(Path("/home/x/machine.toml"), python="/usr/bin/python3", path="/home/x/.local/bin:/usr/bin")
    assert "ExecStart=/usr/bin/python3 -m vataga --config /home/x/machine.toml engine daemon" in text
    assert "Restart=on-failure" in text and "WantedBy=default.target" in text
    assert "PATH=/home/x/.local/bin:/usr/bin" in text           # the agents' commands (hermes) are found


def test_install_writes_the_unit_and_installs_nothing(machine, tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    code = cli.run(["--config", str(machine.machine), "engine", "install", "--unit-dir", str(tmp_path / "units")])
    unit = tmp_path / "units" / "vataga-engine.service"
    assert code == 0 and unit.is_file() and "engine daemon" in unit.read_text()
    assert calls == [] and "systemctl --user" in capsys.readouterr().out


def test_the_answer_signals_the_daemon_instead_of_running_a_step_when_it_runs(machine, monkeypatch, capsys):
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()
    machine.journal(1).append({"asked": "owner yes on merge", "options": {}, "head": "h1", "source": "engine"})
    monkeypatch.setattr(cli, "engine_of", lambda args: (machine.connect(found.loaded, REPOSITORY), REF1))
    monkeypatch.setattr(run, "step", lambda *a: pytest.fail("the answer ran a step itself"))
    with daemon.serving(machine.state):             # the daemon holds its lock
        assert daemon.running(machine.state)
        code = cli.run(["--config", str(machine.machine), "engine", "answer", f"{REPOSITORY}#1", "yes"])
    assert code == 0 and "daemon" in capsys.readouterr().out
    assert machine.journal(1).read()[-1]["result"] == "yes"
    assert not daemon.running(machine.state)
    assert daemon.wakes(machine.state) == [f"{REPOSITORY}#1"]


def test_a_second_daemon_is_refused(machine):
    with daemon.serving(machine.state):
        with pytest.raises(daemon.AlreadyRunning):
            with daemon.serving(machine.state):
                pass


def test_tasks_show_the_step_since_when_the_last_agent_output_and_the_pr(machine):
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()                                    # parallel 1: task 1 runs, task 2 waits in the queue
    journal = machine.journal(1)
    journal.append({"step": "reviewer", "result": "no_go", "data": {"findings": ["a"]}, "head": "h1", "source": "role"})
    rows = daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())
    by_ref = {row.reference: row for row in rows}
    one, two = by_ref[f"{REPOSITORY}#1"], by_ref[f"{REPOSITORY}#2"]
    assert one.last_output.startswith("reviewer: no_go") and "findings" in one.last_output
    assert one.since and one.pr == "none" and two.step == "queued" and two.since == ""
    text = "\n".join(daemon.render_tasks(rows))
    assert f"{REPOSITORY}#1" in text and "since" in text and "pr:" in text


def test_the_queue_lists_tasks_in_order_with_the_mode_and_parallel(machine):
    machine.set('[queue]\nparallel = 1\norder = ["demo#2"]\n')
    for number in (1, 2):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()
    lines = daemon.render_queue(found.loaded, daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts()))
    assert lines[0] == "mode: always  parallel: 1  running: 1"
    assert lines[1].split()[:2] == ["1.", "demo#2"] and lines[2].split()[:2] == ["2.", "demo#1"]
    assert "running" in lines[1]


def test_the_shipped_settings_hold_every_number_the_daemon_uses():
    loaded = settings.load(None, "/nonexistent/machine.toml", shipped=shipped.DIR)
    for key in ("daemon.poll_interval", "daemon.safety_interval", "daemon.watch_interval", "daemon.failures"):
        assert isinstance(loaded.value(key), int) and loaded.value(key) >= 1
    assert loaded.value("queue.schedule") == [] and loaded.value("queue.order") == []


# ---- with the real step: a queued task moves to an open PR and stops at the merge question

def test_a_queued_task_moves_to_the_merge_question_with_no_command(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("engine_test_run_fakes", Path(__file__).with_name("test_run.py"))
    fakes = importlib.util.module_from_spec(spec)
    sys.modules["engine_test_run_fakes"] = fakes
    spec.loader.exec_module(fakes)
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    world, agent, engine = fakes.build(tmp_path, fakes.SCRIPT, running=1)
    engine.tracker.queue_candidates = lambda: [engine.tracker.task(fakes.NUMBER)]
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{fakes.REPOSITORY}]\nengine = "new"\ntracker = "github:acme/demo"\n')
    found = daemon.Daemon(tmp_path / "machine.toml", state=tmp_path / "state", connect=lambda loaded, repository: engine,
                          pool=Inline(), log=lambda text: None)
    for _ in range(40):
        found.tick()
        if world.created:
            break
    assert world.created == 1 and world.status == "taken"          # the PR is open, nobody ran a command
    found.tick()
    assert [e["asked"] for e in fakes.journal(tmp_path).read() if "asked" in e][-1] == "owner yes on merge" and not world.merged
    assert [m["role"] for m in agent.started] == ["worker", "reviewer", "worker", "reviewer"]


# ---- the queue: blockers

def test_plain_queued_tasks_are_ordered_by_their_blockers(machine):
    for number in (1, 2, 3):
        machine.tracker.add(number)
    machine.tracker.blocks[1] = [3]
    assert queue_tree.ordered(read_queue(machine.tracker).tree)[0] == [2, 3, 1]


def test_a_task_held_by_a_blocker_without_a_pr_takes_no_slot(machine):
    machine.tracker.add(1)
    machine.tracker.add(2)
    machine.tracker.add(9, status="other")          # open, not queued, no PR
    machine.tracker.blocks[1] = [9]
    found = machine.daemon()
    found.tick()
    assert machine.calls == [2]                     # task 1 is skipped, task 2 has the one slot
    assert machine.journal(1).read() == []


def test_a_held_task_starts_once_its_blocker_closes(machine):
    machine.tracker.add(1)
    machine.tracker.add(9, status="other")
    machine.tracker.blocks[1] = [9]
    found = machine.daemon()
    found.tick()
    assert machine.calls == []
    machine.tracker.add(9, status="other", state="closed")
    machine.time += 1000
    found.tick()
    assert machine.calls == [1]


def test_wait_for_blockers_off_starts_a_held_task(machine):
    machine.set("[repository_defaults]\nwait_for_blockers = false\n[queue]\nparallel = 1\n")
    machine.tracker.add(1)
    machine.tracker.add(9, status="other")
    machine.tracker.blocks[1] = [9]
    machine.daemon().tick()
    assert machine.calls == [1]


# ---- the restart on new code

CODE = '[daemon]\ncode_repository = "demo"\n'


def moving(machine, text=CODE, **options):
    """A daemon whose code is at `c1` while the base of `code_repository` is at `c1`; the test moves it."""
    machine.set(text + "[queue]\nparallel = 1\n")
    machine.host.heads = {"main": "c1"}
    machine.checkout = FakeCheckout("c1")
    return machine.daemon(checkout=machine.checkout, **options)


def test_a_moved_base_stops_new_steps_waits_for_the_running_one_and_exits_75(machine):
    pool = Held()
    found = moving(machine, pool=pool)
    machine.tracker.add(1)
    machine.tracker.add(2)
    found.tick()
    assert machine.calls == []                      # held: the step of task 1 runs
    machine.host.heads["main"] = "c2"
    machine.time += 61
    found.tick()
    assert found.exit_code is None and not machine.checkout.updates     # a step still runs: wait for it
    pool.release()
    found.tick()
    assert machine.calls == [1] and 2 not in machine.calls               # nothing new started
    assert found.exit_code == daemon.RESTART_CODE == 75
    assert machine.checkout.updates == [("origin", "main")]              # fast-forwarded before the exit


def test_a_checkout_that_cannot_fast_forward_is_an_inbox_entry_and_no_restart(machine):
    found = moving(machine)
    machine.checkout.refused = "diverged"
    machine.host.heads["main"] = "c2"
    machine.time += 61
    found.tick()
    found.tick()
    assert found.exit_code is None
    entries = Journal(REPOSITORY, 0, machine.state).read()
    assert [e["asked"] for e in entries if "asked" in e] == ["daemon: cannot update"]       # once, not at every poll
    assert "diverged" in next(e for e in entries if "asked" in e)["reason"]
    items = inbox.listing(machine.state, lambda repository: None)
    assert [(i.reference, i.step) for i in items] == [("demo#0", "daemon: cannot update")]


def test_restart_on_update_false_does_nothing(machine):
    found = moving(machine, CODE + "restart_on_update = false\n")
    machine.host.heads["main"] = "c2"
    machine.time += 61
    machine.tracker.add(1)
    found.tick()
    assert found.exit_code is None and machine.calls == [1] and not machine.checkout.updates


def test_without_code_repository_nothing_happens(machine):
    found = moving(machine, "")
    machine.host.heads["main"] = "c2"
    machine.time += 61
    found.tick()
    assert found.exit_code is None and not machine.checkout.updates


def test_a_base_equal_to_the_start_commit_changes_nothing(machine):
    found = moving(machine)
    machine.time += 61
    found.tick()
    assert found.exit_code is None and not machine.checkout.updates


def test_a_package_not_in_a_git_checkout_is_logged_and_never_restarts(machine):
    machine.set(CODE)
    machine.host.heads = {"main": "c2"}
    found = machine.daemon(checkout=FakeCheckout(None))
    found.tick()
    assert found.exit_code is None


def test_the_unit_restarts_the_service_on_the_restart_code():
    text = daemon.unit_text(Path("/home/x/machine.toml"), python="/usr/bin/python3", path="/usr/bin")
    assert "RestartForceExitStatus=75" in text


def test_the_checkout_fast_forwards_a_real_repository(tmp_path):
    def git(where, *args):
        return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    origin, mine = tmp_path / "origin", tmp_path / "mine"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    (origin / "a").write_text("1")
    (origin / "__init__.py").write_text("")       # the package's own file, tracked
    git(origin, "add", "a", "__init__.py")
    git(origin, "commit", "-m", "one")
    subprocess.run(["git", "clone", str(origin), str(mine)], check=True, capture_output=True)
    checkout = daemon.Checkout(mine)
    first = checkout.head()
    assert first == git(origin, "rev-parse", "HEAD")
    (origin / "a").write_text("2")
    git(origin, "commit", "-am", "two")
    checkout.update("origin", "main")
    assert checkout.head() == git(origin, "rev-parse", "HEAD") != first
    (mine / "a").write_text("dirty")
    git(origin, "commit", "--allow-empty", "-m", "three")
    with pytest.raises(daemon.CannotUpdate):
        checkout.update("origin", "main")
    git(mine, "checkout", "--", "a")
    git(mine, "commit", "--allow-empty", "-m", "mine")
    with pytest.raises(daemon.CannotUpdate):                # diverged
        checkout.update("origin", "main")
    assert daemon.Checkout(tmp_path).head() is None         # not a checkout


# ---- an idle daemon costs (almost) nothing: no outside call and no journal read between two polls

class Counting:
    """Counts the calls of the named methods of an object (the fakes' reads: tracker, code host, git)."""

    def __init__(self, calls, prefix, target, names):
        for name in names:
            original = getattr(target, name)
            setattr(target, name, self._count(calls, f"{prefix}.{name}", original))

    @staticmethod
    def _count(calls, key, original):
        def counted(*args, **kwargs):
            calls[key] = calls.get(key, 0) + 1
            return original(*args, **kwargs)
        return counted


def test_an_idle_daemon_makes_no_outside_call_and_reads_no_unchanged_journal_between_polls(machine, monkeypatch):
    machine.tracker.add(1)                          # a worker agent runs
    machine.tracker.add(2)                          # recorded and waiting for the owner
    machine.set("[queue]\nparallel = 2\n")
    found = machine.daemon()
    found.tick()
    machine.finish(2)
    found.tick()
    found.tick()
    assert [e["step"] for e in machine.journal(2).read() if "step" in e] == ["worker"]
    reads, calls = [], {}
    original = Journal.read
    monkeypatch.setattr(Journal, "read", lambda self: (reads.append(self.path), original(self))[1])
    Counting(calls, "tracker", machine.tracker, ["task", "queue_candidates", "blockers", "epic_tasks"])
    Counting(calls, "host", machine.host, ["pr_for_branch", "branch_head", "checks", "default_branch"])
    Counting(calls, "git", machine.git, ["branch", "base_ahead", "conflict"])
    machine.time += 1                               # the next poll is some seconds away: only watch passes follow
    found.next_poll = machine.time + 100
    for _ in range(20):
        machine.time += 2
        found.tick()
    assert calls == {}
    assert reads == []
    assert machine.calls == [1, 2, 2, 2]            # nothing was stepped either


def test_a_task_whose_facts_did_not_change_is_read_again_only_every_quiet_poll_interval(machine):
    machine.set("[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nquiet_poll_interval = 300\nsafety_interval = 100000000\n")
    machine.tracker.add(1)
    machine.tracker.add(2)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()                                    # task 1 is recorded and waits for the owner; task 2 starts
    calls = {}
    Counting(calls, "host", machine.host, ["pr_for_branch"])
    for _ in range(10):                             # ten minutes of polls, nothing changes
        machine.time += 60
        found.tick()
    assert calls["host.pr_for_branch"] <= 2 * 3 + 2     # two tasks, one read each at most 300 s (+ the step's own reads)


def test_a_change_after_a_quiet_stretch_is_noticed_at_the_next_quiet_poll_and_then_polled_fast(machine):
    machine.set("[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nquiet_poll_interval = 300\nsafety_interval = 100000000\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()
    before = list(machine.calls)
    machine.git.ahead = 1                           # the base moved
    for _ in range(5):
        machine.time += 60
        found.tick()
    assert machine.calls == before + [1]            # seen by the poll at 300 s; one step answers it


def test_woken_tasks_waiting_for_a_slot_do_not_read_their_journals_each_pass(machine, monkeypatch):
    for number in (1, 2, 3):
        machine.tracker.add(number)
    found = machine.daemon()
    found.tick()                                    # task 1 runs, tasks 2 and 3 wait for the slot
    found.tick()                                    # the watch has looked at task 1's new journal once
    reads = []
    original = Journal.read
    monkeypatch.setattr(Journal, "read", lambda self: (reads.append(self.path), original(self))[1])
    for _ in range(10):
        machine.time += 2
        found.tick()
    assert reads == [] and machine.calls == [1]


# ---- the workflows of a repository: starting points, order, slots, new rounds

PR_WORKFLOW = """
[repository_defaults]
workflows = ["task", "pr comments"]
[workflows."pr comments".nodes.worker]
kind = "role"
role = "worker"
next = "done"
""" + trimmed([]) + """
[workflows."pr comments"]
works_on = "fake pr"
starts_from = "fake prs"
start = "worker"
"""        # the shipped scheme of `pr comments` cut down to one role; the table of the workflow is last, tests append its keys


class PrSource:
    """A source of references of the workflow `pr`: what it finds is set by the test; it counts its calls and what it was asked since."""

    def __init__(self):
        self.found, self.since, self.facts = [], [], []

    def find(self, engine, workflow, since):
        self.since.append(since)
        return [(Ref(engine.repository, workflow, str(number), "pr-"), version) for number, version in self.found]

    def read(self, engine, ref, entries):
        self.facts.append(ref.text())
        return Facts(None, None, "main", None, "none", False, title=f"PR {ref.id}")


@pytest.fixture
def prs(machine, monkeypatch):
    source = PrSource()
    monkeypatch.setitem(works_on.WORKS_ON, "fake pr", works_on.WorksOn(
        source.read, lambda engine, facts: facts.title, lambda engine, facts: None, lambda facts: (facts.title,)))
    monkeypatch.setitem(works_on.SOURCES, "fake prs", works_on.Source("fake pr", source.find))
    return source


def poll_again(machine, found):
    machine.time += 61
    found.tick()


def test_a_workflow_the_repository_does_not_list_never_calls_its_source(machine, prs):
    machine.set("[queue]\nparallel = 1\n" + PR_WORKFLOW.replace('["task", "pr comments"]', '["task"]'))
    prs.found = [(3, "v1")]
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    poll_again(machine, found)
    assert prs.since == [] and machine.refs == [f"{REPOSITORY}#1"]


def test_the_first_poll_of_a_workflow_that_starts_from_now_writes_one_starting_point_and_hands_it_to_the_source(machine, prs):
    machine.set(PR_WORKFLOW + "starts_from_now = true\n")
    found = machine.daemon()
    found.tick()
    poll_again(machine, found)
    points = [e for e in Journal(REPOSITORY, 0, machine.state).read() if "started_from" in e]
    assert [e["started_from"] for e in points] == ["pr comments"]
    assert prs.since == [points[0]["at"]] * 2


def test_a_restarted_daemon_reads_the_starting_point_and_does_not_reset_it(machine, prs):
    machine.set(PR_WORKFLOW + "starts_from_now = true\n")
    first = machine.daemon()
    first.tick()
    point = prs.since[0]
    prs.since.clear()
    machine.time += 61
    again = machine.daemon()
    again.tick()
    assert prs.since == [point]
    assert len([e for e in Journal(REPOSITORY, 0, machine.state).read() if "started_from" in e]) == 1


def test_a_workflow_that_does_not_start_from_now_gets_no_since_and_no_starting_point(machine, prs):
    machine.set(PR_WORKFLOW)
    found = machine.daemon()
    found.tick()
    assert prs.since == [None] and Journal(REPOSITORY, 0, machine.state).read() == []


def holding(machine):
    """A step that starts an agent and keeps its slot."""
    def behaviour(engine, ref):
        handle = f"agent-{ref.name()}"
        Journal(engine.repository, ref.name(), engine.state).append({"started": "worker", "handle": handle, "source": "engine"})
        machine.agent.state[handle] = RUNNING
        return Outcome(Step("worker"), "started")
    return behaviour


def test_workflow_order_steps_a_woken_pr_before_a_task_with_one_slot(machine, prs):
    machine.set('[queue]\nparallel = 1\nworkflow_order = ["pr comments", "task"]\n' + PR_WORKFLOW)
    machine.tracker.add(12)
    prs.found = [(3, "v1")]
    machine.by_ref = holding(machine)
    machine.daemon().tick()
    assert machine.refs == [f"{REPOSITORY}#pr-3"]


def test_a_workflow_that_takes_no_slot_is_stepped_with_every_slot_busy(machine, prs):
    machine.set('[queue]\nparallel = 1\n' + PR_WORKFLOW + "takes_slot = false\n")
    machine.tracker.add(12)
    prs.found = [(3, "v1")]
    machine.by_ref = lambda engine, ref: holding(machine)(engine, ref) if ref.workflow == "task" else Outcome(Wait("x"))
    found = machine.daemon()
    found.tick()
    assert sorted(machine.refs) == [f"{REPOSITORY}#12", f"{REPOSITORY}#pr-3"]     # task 12 holds the only slot; pr-3 ran beside it
    prs.found = [(3, "v1"), (4, "v1")]
    poll_again(machine, found)                      # task 12 still holds the only slot
    assert f"{REPOSITORY}#pr-4" in machine.refs


def ending(machine):
    machine.by_ref = lambda engine, ref: Outcome(End("done"))


def test_an_ended_reference_found_again_with_a_new_version_is_woken_and_with_the_same_one_is_not(machine, prs):
    machine.set(PR_WORKFLOW)
    ending(machine)
    prs.found = [(3, "v1")]
    found = machine.daemon()
    found.tick()
    assert machine.refs == [f"{REPOSITORY}#pr-3"]
    poll_again(machine, found)
    assert machine.refs == [f"{REPOSITORY}#pr-3"]       # ended, the same version
    prs.found = [(3, "v2")]
    poll_again(machine, found)
    assert machine.refs == [f"{REPOSITORY}#pr-3"] * 2   # a new round


def test_an_ended_reference_with_a_new_version_is_woken_after_a_daemon_restart(machine, prs):
    machine.set(PR_WORKFLOW)
    ending(machine)
    journal = Journal(REPOSITORY, "pr-3", machine.state)
    journal.append({"step": "worker", "result": "done", "source": "role"})
    journal.append({"ended": "done", "again": "", "source": "engine"})
    journal.append({"step": "cleanup", "result": "ok", "source": "engine"})
    prs.found = [(3, "v2")]
    machine.daemon().tick()
    assert machine.refs == [f"{REPOSITORY}#pr-3"]


def test_a_cleaned_last_round_ends_a_closed_reference_but_a_cleanup_before_a_later_ended_does_not(machine, prs, monkeypatch):
    machine.set(PR_WORKFLOW)
    journal = Journal(REPOSITORY, "pr-3", machine.state)
    for entry in ({"step": "cleanup", "result": "ok"}, {"step": "worker", "result": "done"}, {"ended": "done", "again": ""}):
        journal.append({**entry, "source": "engine"})
    found = machine.daemon()
    engine = found.engine(REPOSITORY)
    ref = Ref(REPOSITORY, "pr comments", "3", "pr-")
    monkeypatch.setattr(run, "read", lambda *a, **k: Facts(None, None, "main", None, "none", True))
    found.add_begun(engine, ref)
    assert not found.known[ref.text()].ended            # its cleanup is of an earlier round


def begin_from(machine, prs, monkeypatch, entries, reads, ref=Ref(REPOSITORY, "pr comments", "3", "pr-")):
    """add_begun over a journal made of `entries` of `ref`; `reads` collects the tracker reads it makes."""
    machine.set(PR_WORKFLOW)
    journal = Journal(REPOSITORY, ref.name(), machine.state)
    for entry in entries:
        journal.append({"source": "engine", **entry})
    found = machine.daemon()
    engine = found.engine(REPOSITORY)

    def read(*a, **k):
        reads.append(1)
        return Facts(None, None, "main", None, "none", True)
    monkeypatch.setattr(run, "read", read)
    found.add_begun(engine, ref)
    return found.known[ref.text()]


def test_ended_journal_not_read(machine, prs, monkeypatch):
    reads = []
    known = begin_from(machine, prs, monkeypatch, [{"step": "merge", "result": "ok"}, {"ended": "done", "again": ""},
                                              {"step": "cleanup", "result": "ok"}], reads, Ref(REPOSITORY, "task", "3"))
    assert known.ended and not reads


def test_cleaned_but_not_ended_is_read_once(machine, prs, monkeypatch):
    reads = []
    known = begin_from(machine, prs, monkeypatch, [{"step": "worker", "result": "done"}, {"ended": "done", "again": ""},
                                              {"step": "cleanup", "result": "ok"}], reads)
    assert known.ended and len(reads) == 1


def test_again_when_ended_entry(machine, prs, monkeypatch):
    reads = []
    known = begin_from(machine, prs, monkeypatch, [{"step": "merge", "result": "ok"}, {"ended": "done", "again": ""},
                                              {"step": "cleanup", "result": "ok"}, {"step": "worker", "result": "done"},
                                              {"ended": "done", "again": ""}], reads, Ref(REPOSITORY, "task", "3"))
    assert not known.ended and not reads        # the merge belongs to an earlier round; no cleanup after the last ended


JOURNALS = Path(__file__).parent / "fixtures" / "journals"


def journal_dirs():
    dirs = [JOURNALS]
    if os.environ.get("VATAGA_JOURNALS"):
        dirs.append(Path(os.environ["VATAGA_JOURNALS"]))
    return dirs


_TAGGED = {"merge": frozenset({"delivers", "final"}), "merge locally": frozenset({"delivers", "final"}), "close task": frozenset({"closes"})}
TASK_TAGS = lambda node: _TAGGED.get(node, frozenset())      # noqa: E731


def test_ended_journals_classified_without_reads(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a tracker call")
    monkeypatch.setattr(run, "read", refuse)
    files = [file for folder in journal_dirs() for file in sorted(folder.rglob("*.jsonl"))]
    assert files
    for file in files:
        entries = [json.loads(line) for line in file.read_text().splitlines() if line.strip()]
        assert daemon.journal_class(entries, "cleanup", TASK_TAGS) in ("ended", "cleaned", "open"), file
    expected = {"ended-task": "ended", "ended-pr": "ended", "cleaned-open": "cleaned"}
    for name, kind in expected.items():
        entries = [json.loads(line) for line in (JOURNALS / f"{name}.jsonl").read_text().splitlines()]
        assert daemon.journal_class(entries, "cleanup", TASK_TAGS) == kind, name


def test_twenty_references_with_unchanged_versions_are_read_once_each_over_two_polls(machine, prs):
    machine.set(PR_WORKFLOW)
    machine.by_ref = lambda engine, ref: Outcome(Wait("x"))
    prs.found = [(n, "v1") for n in range(1, 21)]
    found = machine.daemon()
    found.tick()
    poll_again(machine, found)
    assert len(prs.facts) == 20


def test_tasks_show_the_workflow_of_each_reference(machine, prs):
    machine.set(PR_WORKFLOW)
    prs.found = [(3, "v1")]
    machine.tracker.add(1)
    found = machine.daemon()
    found.poll()
    rows = daemon.task_rows(found.loaded, found.engines(), machine.state, found.facts())
    assert {row.reference: row.workflow for row in rows} == {f"{REPOSITORY}#1": "task", f"{REPOSITORY}#pr-3": "pr comments"}
    assert "workflow: pr" in "\n".join(daemon.render_tasks(rows))


# ---- the epic snapshot (store.EpicEntry)

EPIC_REFERENCE = f"{REPOSITORY}#10"


def with_epic(machine, members=range(11, 18), closed=(11, 12)):
    """An epic #10 in the queue with seven member tasks (the `closed` ones closed); the steps of the members only wait."""
    machine.tracker.add(10)
    for number in members:
        machine.tracker.add(number, "ready", "closed" if number in closed else "open")
    machine.tracker.members[10] = list(members)
    machine.by_ref = lambda engine, ref: Outcome(Wait("owner yes on merge"))
    return machine.daemon()


def snapshot(found):
    return found.epics_stored()[EPIC_REFERENCE]


def test_epic_snapshot_counts(machine):
    found = with_epic(machine)
    assert found.epics_stored() == {}
    found.tick()
    entry = snapshot(found)
    assert entry.progress() == "done 2, all 7" and entry.id == "10" and entry.title == "task 10"
    assert entry.members[11].state == "closed" and entry.members[13].state == "open" and entry.order == tuple(range(11, 18))


def test_a_task_row_taken_as_an_epic_keeps_the_labels(machine):
    found = with_epic(machine)
    task = Task(10, "task 10", "open", "queue", labels=("qa",), subtasks=1)
    engine = SimpleNamespace(tracker=SimpleNamespace(epic_members=lambda id: []))
    entries, _ = found.queue_entries(engine, [QueueEntry("task", task=task)], None)
    assert entries[0].epic.labels == ("qa",)


def test_epic_entry_from_tree(machine):
    found = with_epic(machine)
    found.tick()
    first = snapshot(found)
    closed, _ = queue_tree.closed(found.trees[REPOSITORY], 13)
    found.trees[REPOSITORY] = closed                        # the tree moved: nothing is read, the entry follows it
    entry = snapshot(found)
    assert entry.progress() == "done 3, all 7" and entry.members[13].state == "closed"
    assert entry.order == tuple(range(11, 18)) and entry.read_at == found.trees[REPOSITORY].read_at
    assert entry.first_read == first.first_read and entry.members[13].first_seen == first.members[13].first_seen


def test_no_epic_reads_outside_the_tree(machine):
    found = with_epic(machine)
    asked = []
    original = machine.tracker.epic_members
    machine.tracker.epic_members = lambda id: asked.append(("epic_members", id)) or original(id)
    found.tick()
    machine.time += 1800
    found.tick()
    assert [call for call in asked if call[0] == "epic_members"]
    assert not hasattr(found, "read_epics") and not hasattr(found, "epic_due")


def close_by(machine, found, number, step):
    """The engine's step `step` of member `number` closes it (or delivers it) and is journalled ok."""
    def behave(engine, ref):
        if int(ref.id) == number:
            machine.tracker.tasks[number] = machine.tracker.tasks[number].__class__(number, "task", "closed", None, "u", "")
            return Outcome(Step(step), "ok")
        return Outcome(Wait("owner yes on merge"))
    machine.by_ref = behave
    found.wake(f"{REPOSITORY}#{number}", "test")
    found.tick()
    machine.by_ref = lambda engine, ref: Outcome(Wait("owner yes on merge"))


def test_member_closing_after_first_poll(machine):
    found = with_epic(machine)
    found.tick()
    machine.tracker.add(15, "ready", "closed")              # closed by hand
    machine.time += 120
    found.tick()
    assert snapshot(found).progress() == "done 3, all 7"    # the poll's members read shows it
    close_by(machine, found, 16, "close task")              # the engine's own step: seen at once
    assert snapshot(found).progress() == "done 4, all 7"
    close_by(machine, found, 17, "merge locally")           # delivered: the tracker closes it, the next poll shows it
    machine.time += 120
    found.tick()
    assert snapshot(found).progress() == "done 5, all 7"


def test_dependency_order_change(machine):
    found = with_epic(machine)
    found.tick()
    assert snapshot(found).order == tuple(range(11, 18))
    machine.tracker.blocks[13] = [17]
    machine.time += 1800
    found.tick()
    assert snapshot(found).order.index(17) < snapshot(found).order.index(13)


def test_epic_member_added_first_seen(machine):
    found = with_epic(machine)
    found.tick()
    first = snapshot(found)
    machine.clock_now = datetime(2026, 12, 5, 9, 30)
    machine.tracker.add(18, "ready")
    machine.tracker.members[10].append(18)
    machine.time += 1800
    found.tick()
    entry = snapshot(found)
    assert entry.members[18].first_seen == "2026-12-05T09:30:00" and len(entry.members) == 8
    assert entry.members[13].first_seen == first.members[13].first_seen == "2026-12-04T12:00:00"


def test_epic_snapshot_survives_restart(machine):
    found = with_epic(machine)
    found.tick()
    before = snapshot(found)
    again = machine.daemon()                                # no tick: nothing is read
    assert again.epics_stored() == {EPIC_REFERENCE: before}


def test_first_read_immutable(machine):
    found = with_epic(machine)
    found.tick()
    first = snapshot(found)
    machine.clock_now = datetime(2026, 12, 6, 8, 0)
    machine.time += 1800
    found.tick()
    later = snapshot(found)
    assert later.read_at == first.read_at + 1800 and later.first_read == first.first_read == "2026-12-04T12:00:00"
    again = machine.daemon()
    machine.clock_now = datetime(2026, 12, 7, 8, 0)
    machine.time += 1800
    again.tick()
    assert snapshot(again).first_read == first.first_read and snapshot(again).read_at > later.read_at


def test_an_epic_whose_list_mark_changes_is_read_again_at_once(machine):
    found = with_epic(machine)
    found.tick()
    machine.tracker.add(15, "ready", "closed")
    machine.tracker.tasks[10] = machine.tracker.tasks[10].__class__(10, "task 10", "open", "queue", "u", "", "changed")
    machine.time += 61                                      # the next poll, not the next refresh
    found.tick()
    assert snapshot(found).progress() == "done 3, all 7"


def test_facts_mapping_unchanged(machine):
    from tests.engine.test_store import FLAT
    (machine.state / "daemon").mkdir(parents=True)
    (machine.state / "daemon" / "facts.json").write_text(FLAT.read_text())
    flat = daemon.store.load(machine.state).references
    found = machine.daemon()
    assert found.facts() == flat
    found.save_facts()                                      # nothing differs: the file stays as it was
    found.epic_snap = {"x#e": snapshot_of_nothing()}
    found.save_facts()
    assert machine.daemon().facts() == flat
    assert set(machine.daemon().epics_stored()) == {"x#e"}


def snapshot_of_nothing():
    return daemon.store.EpicEntry("1", "t", {}, (), 1.0, "2026-12-04T12:00:00")


def test_the_shipped_queue_refresh_is_half_an_hour(machine):
    assert machine.daemon().value("daemon.queue_refresh") == 1800


# ---- the listed tasks (store.Listed)

def put_task(machine, number, labels=("bug",), created="2026-11-01T10:00:00Z", status="queue", state="open"):
    machine.tracker.add(number, status, state)
    machine.tracker.tasks[number] = replace(machine.tracker.tasks[number], labels=tuple(labels), created=created)


def listed(found):
    return found.listed()


def test_listed_kept_from_queue(machine):
    put_task(machine, 1)
    found = machine.daemon()
    found.tick()
    entry = listed(found)[f"{REPOSITORY}#1"]
    assert entry == store.Listed("task 1", ("bug",), "2026-11-01T10:00:00Z", "2026-12-04T12:00:00", "2026-12-04T12:00:00")


def test_listed_survives_leaving_list(machine):
    put_task(machine, 1)
    found = machine.daemon()
    found.tick()
    before = listed(found)[f"{REPOSITORY}#1"]
    machine.clock_now = datetime(2026, 12, 5, 9, 0)
    machine.tracker.add(1, "taken")
    machine.time += 1800
    found.tick()
    assert listed(found)[f"{REPOSITORY}#1"] == before


def test_listed_last_listed_moves_while_listed(machine):
    put_task(machine, 1)
    found = machine.daemon()
    found.tick()
    machine.clock_now = datetime(2026, 12, 5, 9, 0)
    machine.time += 1800
    found.tick()
    entry = listed(found)[f"{REPOSITORY}#1"]
    assert entry.first_listed == "2026-12-04T12:00:00" and entry.last_listed == "2026-12-05T09:00:00"


def test_listed_survives_restart(machine):
    put_task(machine, 1)
    found = machine.daemon()
    found.tick()
    assert machine.daemon().listed() == listed(found) != {}


def test_epic_member_listed(machine):
    found = with_epic(machine)
    put_task(machine, 13, status="ready")
    found.tick()
    entry = listed(found)[f"{REPOSITORY}#13"]
    assert entry.labels == ("bug",) and entry.first_listed == "2026-12-04T12:00:00" and entry.created == "2026-11-01T10:00:00Z"
    machine.clock_now = datetime(2026, 12, 5, 9, 0)
    machine.time += 1800
    found.tick()
    assert listed(found)[f"{REPOSITORY}#13"].first_listed == "2026-12-04T12:00:00"


def test_unseen_task_not_counted(machine):
    put_task(machine, 1)
    put_task(machine, 2, status="ready")                # a bug issue never queued, in no epic
    found = machine.daemon()
    found.tick()
    assert list(listed(found)) == [f"{REPOSITORY}#1"]


def test_listed_never_pruned(machine):
    put_task(machine, 1)
    found = machine.daemon()
    found.tick()
    machine.clock_now = datetime(2027, 1, 20, 9, 0)
    machine.tracker.add(1, "taken")
    machine.time += 400 * 86400
    found.tick()
    assert f"{REPOSITORY}#1" in listed(found)
    assert machine.daemon().listed().keys() == listed(found).keys()


# ---- stopping a running task (the owner's Stop; the processes' side is tests/engine/test_agents.py)

def stopping_machine(machine, handles=("agent-1",)):
    """A task whose worker runs under `handles` (one `started` entry each, the last of them the live one)."""
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    for handle in handles[1:]:
        machine.journal(1).append({"started": "reviewer", "handle": handle, "runs": "agent", "source": "engine"})
        machine.agent.state[handle] = RUNNING
    return found, machine.connect(found.loaded, REPOSITORY)


def stop_entries(machine):
    return [e for e in machine.journal(1).read() if "stopping" in e or e.get("action") == "stop"]


def test_stop_intent_first(machine):
    found, engine = stopping_machine(machine, ("agent-1", "agent-2"))
    machine.agent.answers = {"agent-1": ["signalled"], "agent-2": ["signalled"]}
    inbox.stop_task(engine, REF1)
    assert machine.agent.stops == []                                         # nothing is signalled before the entry is in the journal
    [entry] = stop_entries(machine)
    assert entry["stopping"] == [{"step": "worker", "handle": "agent-1"}, {"step": "reviewer", "handle": "agent-2"}] and entry["source"] == "owner"
    found.watch_agents()
    assert [h for h, _ in machine.agent.stops] == ["agent-1", "agent-2"]


def test_scrub_on_stop(machine):
    found, engine = stopping_machine(machine, ("agent-1", "agent-2"))
    machine.agent.scrubbing = False
    inbox.stop_task(engine, REF1)
    found.watch_agents()
    assert [h for h, _ in machine.agent.scrubs] == ["agent-1", "agent-2"]
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"] == []        # no terminal entry before every folder is scrubbed
    machine.agent.scrubbing = True
    found.watch_agents()
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"][-1]["aborted"] == ["worker", "reviewer"]


def test_scrub_after_crash(machine):
    machine.tracker.add(1)
    machine.daemon().tick()                                       # the worker is started under agent-1 and journalled; this daemon "dies"
    machine.agent.state["agent-1"] = RUNNING
    machine.agent.pending = ["left-over", "agent-1"]
    found = machine.daemon()
    found.tick()
    assert [h for h, _ in machine.agent.scrubs] == ["left-over"]       # agent-1's step is unfinished: its read scrubs it
    found.tick()
    assert [h for h, _ in machine.agent.scrubs] == ["left-over"]       # once, at start


def test_stop_entry_is_single_line(machine):
    found, engine = stopping_machine(machine, ("agent-1", "agent-2"))
    inbox.stop_task(engine, REF1)
    found.watch_agents()
    lines = [l for l in machine.journal(1).path.read_text().splitlines() if '"action": "stop"' in l]
    assert len(lines) == 1                                           # one line: a crash leaves the whole entry or none
    assert json.loads(lines[0])["aborted"] == ["worker", "reviewer"] and json.loads(lines[0])["reason"] == "stopped by the owner"


def test_no_step_while_stopping(machine):
    found, engine = stopping_machine(machine)
    machine.agent.answers = {"agent-1": ["signalled"]}
    inbox.stop_task(engine, REF1)
    found.watch_agents()
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"] == []
    assert run.stopping_of(machine.journal(1).read()) is not None     # still open: `decide` starts nothing (tests/engine/test_run.py)


def test_two_handles_one_survives(machine):
    found, engine = stopping_machine(machine, ("agent-1", "agent-2"))
    machine.agent.answers = {"agent-2": ["signalled", "signalled", "gone"]}
    inbox.stop_task(engine, REF1)
    found.watch_agents()
    found.watch_agents()
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"] == []       # the second handle is still alive
    found.watch_agents()
    assert len([e for e in machine.journal(1).read() if e.get("action") == "stop"]) == 1


def test_crash_before_signal(machine):
    found, engine = stopping_machine(machine)
    inbox.stop_task(engine, REF1)
    del found                                                    # the daemon dies after the intent, before any signal
    fresh = machine.daemon()
    fresh.tick()
    fresh.watch_agents()
    assert machine.agent.stops and len([e for e in machine.journal(1).read() if e.get("action") == "stop"]) == 1


def test_crash_during_grace(machine):
    found, engine = stopping_machine(machine)
    machine.agent.answers = {"agent-1": ["signalled"]}
    inbox.stop_task(engine, REF1)
    machine.time = datetime.now().timestamp()
    found.watch_agents()
    assert machine.agent.stops == [("agent-1", False)]                # inside the grace: SIGTERM only
    del found
    machine.time = datetime.now().timestamp() + 11                    # the journal stamps entries with the wall clock
    fresh = machine.daemon()
    fresh.tick()
    machine.agent.answers = {"agent-1": ["gone"]}
    fresh.watch_agents()
    assert ("agent-1", True) in machine.agent.stops                                 # SIGKILL after the grace
    assert len([e for e in machine.journal(1).read() if e.get("action") == "stop"]) == 1


def test_unknown_ownership_keeps_the_stop_open(machine):
    found, engine = stopping_machine(machine)
    machine.agent.answers = {"agent-1": ["unknown"]}
    inbox.stop_task(engine, REF1)
    found.watch_agents()
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"] == []


def test_stop_without_running_agent(machine):
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    machine.finish(1)
    found.tick()                                            # the worker is recorded: nothing is unfinished
    engine = machine.connect(found.loaded, REPOSITORY)
    inbox.stop_task(engine, REF1)
    assert [e for e in machine.journal(1).read() if e.get("action") == "stop"][-1]["aborted"] == []
    assert not [e for e in machine.journal(1).read() if "stopping" in e]


def test_setup_failing_n_times_is_tried_again_then_gave_up(machine):
    machine.set("[daemon]\nfailures = 3\n")
    machine.tracker.add(1)

    def behaviour(engine, number):
        journal = Journal(engine.repository, number, engine.state)
        journal.append({"started": "setup", "source": "engine"})
        journal.append({"step": "setup", "result": "failed", "head": None, "source": "engine", "data": {"tail": "x"}})
        return Outcome(Step("setup"), "failed")
    machine.behaviour = behaviour
    found = machine.daemon()
    for _ in range(10):
        found.tick()
        machine.time += 61
    assert machine.calls == [1, 1, 1]
    assert inbox.open_ask(machine.journal(1).read())["asked"] == "setup: gave up"


# ---- the queue tree the daemon reads and keeps (read_queue)

class TreeTracker:
    """A tracker that serves rows with the C1 counts (`task_of` of the GitHub adapter: the `issue_dependencies_summary` and
    `sub_issues_summary` of an issues row) and counts every call; a call in `down` fails."""

    def __init__(self):
        self.rows, self.queued, self.members, self.blocked = {}, [], {}, {}
        self.calls, self.down = [], set()

    def add(self, number, open_blockers=0, total=None, subtasks=0, state="open", updated=None):
        self.rows[number] = Task(number, f"task {number}", state, "queue", updated=updated or f"u{number}", open_blockers=open_blockers,
                                 blockers_total=open_blockers if total is None else total, subtasks=subtasks)

    def call(self, name, *arguments):
        self.calls.append((name, *arguments))
        if name in self.down:
            raise RuntimeError(f"{name} is down")

    def count(self, name):
        return sum(call[0] == name for call in self.calls)

    def queue(self):
        from vataga.engine.ports import QueueEntry
        self.call("queue")
        return [QueueEntry("task", task=self.rows[n]) for n in self.queued]

    def epic_members(self, id):
        self.call("epic_members", id)
        return [self.rows[n] for n in self.members.get(int(id), [])]

    def epic_tasks(self, id):
        self.call("epic_tasks", id)
        return list(self.members.get(int(id), []))

    def blockers(self, number):
        self.call("blockers", number)
        return list(self.blocked.get(number, []))

    def task(self, number):
        self.call("task", number)
        return self.rows[number]

    def mentions(self, me, since):
        return []


def tree_world(machine):
    """Tasks 1 (free), 2 (blocked by 3, outside the queue) and the epic 10 with the members 11 (free) and 12 (blocked by 11)."""
    machine.tracker = tracker = TreeTracker()
    tracker.add(1)
    tracker.add(2, 1, 1)
    tracker.add(3)
    tracker.add(10, subtasks=2)
    tracker.add(11)
    tracker.add(12, 1, 1)
    tracker.queued, tracker.members = [1, 2, 10], {10: [11, 12]}
    tracker.blocked = {2: [3], 12: [11]}
    found = machine.daemon()
    return tracker, found, found.engine(REPOSITORY)


def test_read_queue_counts(machine):
    tracker, found, engine = tree_world(machine)
    tree = found.read_queue(engine, REPOSITORY)
    assert tracker.count("queue") == 1 and tracker.count("epic_members") == 1
    assert sorted(c[1] for c in tracker.calls if c[0] == "blockers") == [2, 12]     # no read for a node with no open blocker
    assert [c[1] for c in tracker.calls if c[0] == "task"] == [3]                   # the blocker outside the queue
    assert found.trees[REPOSITORY] == tree and tree.nodes[2].blockers == (3,) and tree.nodes[10].members == (11, 12)


def test_quiet_poll_reads_only_list_and_epics(machine):
    tracker, found, engine = tree_world(machine)
    found.tick()                                            # the first poll reads the whole tree
    tracker.calls.clear()
    machine.time += 120                                     # the next poll, well inside `daemon.queue_refresh`
    found.tick()
    assert tracker.count("queue") == 1 and tracker.count("epic_members") == 1      # one list and one members read per epic
    assert tracker.count("blockers") == 0 and tracker.count("epic_tasks") == 0 and tracker.count("task") == 0


def test_blockers_read_only_when_totals_change(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    found.read_queue(engine, REPOSITORY)
    assert tracker.count("blockers") == 0
    tracker.add(2, 2, 2)                                    # an edge was added
    tracker.blocked[2] = [3, 1]
    found.read_queue(engine, REPOSITORY)
    assert [c for c in tracker.calls if c[0] == "blockers"] == [("blockers", 2)]
    assert found.trees[REPOSITORY].nodes[2].blockers == (3, 1)


def test_outside_blocker_read_once(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    found.read_queue(engine, REPOSITORY)
    assert tracker.count("task") == 1 and found.trees[REPOSITORY].nodes[3].outside


def test_list_failure_keeps_tree(machine):
    tracker, found, engine = tree_world(machine)
    kept = found.read_queue(engine, REPOSITORY)
    for down in ("queue", "epic_members"):
        tracker.down = {down}
        assert found.read_queue(engine, REPOSITORY) == kept and found.trees[REPOSITORY] == kept
        tracker.add(2, 5, 5)                                # the row changes meanwhile: nothing of it is taken
        assert found.read_queue(engine, REPOSITORY).nodes[2].open_blockers == 1
        tracker.add(2, 1, 1)


def test_failed_blockers_read_keeps_old_blockers(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.add(2, 2, 2)
    tracker.down = {"blockers"}
    assert found.read_queue(engine, REPOSITORY).nodes[2].blockers == (3,)


def test_failed_blockers_read_is_tried_again(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.add(2, 2, 2)
    tracker.blocked[2] = [3, 1]
    tracker.down = {"blockers"}
    found.read_queue(engine, REPOSITORY)
    tracker.down = set()
    tracker.calls.clear()
    found.read_queue(engine, REPOSITORY)                    # the edge is still unread: the next poll reads it
    assert [c for c in tracker.calls if c[0] == "blockers"] == [("blockers", 2)]
    assert found.trees[REPOSITORY].nodes[2].blockers == (3, 1)


def test_tree_survives_restart(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    found.save_facts()
    tracker.calls.clear()
    again = machine.daemon()
    assert again.trees == found.trees
    again.read_queue(again.engine(REPOSITORY), REPOSITORY)
    assert tracker.count("blockers") == 0 and tracker.count("task") == 0


def test_queue_refresh_rebuilds(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    machine.time += 1799
    found.read_queue(engine, REPOSITORY)
    assert tracker.count("blockers") == 0
    machine.time += 1
    found.read_queue(engine, REPOSITORY)
    assert sorted(c[1] for c in tracker.calls if c[0] == "blockers") == [2, 12]
    assert found.trees[REPOSITORY].read_at == machine.time


def test_members_are_noted_listed(machine):
    machine.set('[queue]\nparallel = 1\n')
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    assert {f"{REPOSITORY}#11", f"{REPOSITORY}#12"} <= set(found.listed())


def test_epic_answer_kept_until_row_updated(machine):
    tracker, found, engine = tree_world(machine)
    tracker.add(4, subtasks=None)                           # the tracker does not say whether it is an epic
    tracker.queued.append(4)
    tree = found.read_queue(engine, REPOSITORY)
    assert tracker.count("epic_tasks") == 1 and not tree.nodes[4].epic
    found.read_queue(engine, REPOSITORY)
    assert tracker.count("epic_tasks") == 1
    tracker.add(4, subtasks=None, updated="later")
    tracker.members[4] = [11]
    tree = found.read_queue(engine, REPOSITORY)
    assert tracker.count("epic_tasks") == 2 and tree.nodes[4].epic and tree.nodes[4].members == (11,)


# ---- waiting tasks rest; an engine close frees and wakes

def watch_changed(found):
    """The references `changed` is called for."""
    asked, real = [], found.changed
    found.changed = lambda engine, known: (asked.append(known.ref.text()), real(engine, known))[1]
    return asked


def test_waiting_task_rests_without_reads(machine):
    tracker, found, engine = tree_world(machine)
    asked = watch_changed(found)
    found.tick()
    assert f"{REPOSITORY}#2" not in asked and f"{REPOSITORY}#12" not in asked      # blocked in the tree: no read of its facts
    assert f"{REPOSITORY}#1" in asked and f"{REPOSITORY}#11" in asked                # a free one is read as before


def test_engine_close_frees_and_wakes_without_read(machine):
    tracker, found, engine = tree_world(machine)
    tracker.blocked[2] = [1]                                # task 2 waits for task 1, which is in the queue
    found.tick()
    asked, woken = watch_changed(found), []
    found.wake = lambda reference, why: woken.append((reference, why))
    tracker.calls.clear()
    machine.by_ref = lambda engine, ref: Outcome(Step("close task"), "ok") if ref.id == "1" else Outcome(Wait("owner yes on merge"))
    found.known[f"{REPOSITORY}#1"].ended = False
    found.settle(f"{REPOSITORY}#1", Outcome(Step("close task"), "ok"))
    assert (f"{REPOSITORY}#2", "unblocked in the queue") in woken
    assert asked == [] and tracker.calls == []              # nothing was read
    assert found.trees[REPOSITORY].nodes[1].state == "closed" and queue_tree.free(found.trees[REPOSITORY], 2)


def test_live_blockers_read_before_first_step(machine):
    machine.set("[queue]\nparallel = 3\n")
    tracker, found, engine = tree_world(machine)
    tracker.add(5)
    tracker.queued.append(5)
    tracker.blocked[5] = [3]                                # the live blockers say open; the row's counts (stale) say none
    found.tick()
    assert queue_tree.free(found.trees[REPOSITORY], 5)
    assert 5 not in machine.calls                           # the task waits, it does not start


def test_a_blocker_closed_by_hand_wakes_the_freed_task_at_the_poll(machine):
    tracker, found, engine = tree_world(machine)
    found.tick()
    woken = []
    found.wake = lambda reference, why: woken.append((reference, why))
    tracker.add(2)                                          # its blocker closed outside the engine: the row counts none
    tracker.blocked[2] = []
    machine.time += 120
    found.tick()
    assert (f"{REPOSITORY}#2", "unblocked in the queue") in woken


# ---- the hooks that name a node (handle_hook reads that node, not the sources)

def hook(found, event, **payload):
    found.receive(event, f"d-{len(found.hooks)}-{event}", {"repository": {"full_name": "acme/demo"}, **payload})
    found.read_hooks()


def test_issue_hook_rereads_one_node(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    tracker.add(1, 1, 1, updated="later")
    tracker.blocked[1] = [3]
    hook(found, "issues", issue={"number": 1})
    assert tracker.calls == [("task", 1), ("blockers", 1)]
    assert found.trees[REPOSITORY].nodes[1].blockers == (3,) and found.trees[REPOSITORY].nodes[1].updated == "later"


def test_issue_hook_for_a_closed_task_frees_its_dependents(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    tracker.rows[3] = replace(tracker.rows[3], state="closed")
    hook(found, "issues", issue={"number": 3})
    assert tracker.calls == [("task", 3)] and queue_tree.free(found.trees[REPOSITORY], 2)


def test_label_hook_reads_list(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    tracker.add(4)
    tracker.queued.append(4)
    hook(found, "issues", issue={"number": 4})                  # no node for 4: the (conditional) list is read once
    assert tracker.count("queue") == 1 and tracker.count("task") == 0 and 4 in found.trees[REPOSITORY].nodes


def test_sub_issues_hook_reads_members(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    tracker.add(13)
    tracker.members[10] = [11, 12, 13]
    hook(found, "sub_issues", parent_issue={"number": 10}, sub_issue={"number": 13})
    assert tracker.calls == [("epic_members", "10")]
    assert found.trees[REPOSITORY].nodes[10].members == (11, 12, 13) and 13 in found.trees[REPOSITORY].nodes


def test_sub_issues_hook_keeps_the_nodes_an_earlier_hook_updated(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.rows[3] = replace(tracker.rows[3], state="closed")
    hook(found, "issues", issue={"number": 3})
    tracker.add(13)
    tracker.members[10] = [11, 12, 13]
    before = found.trees[REPOSITORY]
    hook(found, "sub_issues", parent_issue={"number": 10}, sub_issue={"number": 13})
    after = found.trees[REPOSITORY]
    assert after.nodes[3].state == "closed" and queue_tree.free(after, 2)
    assert all(after.nodes[n] == before.nodes[n] for n in before.nodes if n not in (10, 11, 12, 13))
    assert after.entries == before.entries


def test_issue_dependencies_hook_rereads_blockers(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    tracker.calls.clear()
    tracker.blocked[2] = [3, 1]
    hook(found, "issue_dependencies", blocked_issue={"number": 2}, blocking_issue={"number": 1})
    assert tracker.calls == [("blockers", 2)]
    assert found.trees[REPOSITORY].nodes[2].blockers == (3, 1)


def test_dependencies_and_sub_issues_hooks_for_an_unknown_node_read_the_sources(machine):
    tracker, found, engine = tree_world(machine)
    found.read_queue(engine, REPOSITORY)
    for event, payload in (("issue_dependencies", {"blocked_issue": {"number": 99}}), ("sub_issues", {"parent_issue": {"number": 98}})):
        tracker.calls.clear()
        hook(found, event, **payload)
        assert tracker.count("queue") == 1 and tracker.count("blockers") == 0


def test_a_failed_node_read_keeps_the_tree(machine):
    tracker, found, engine = tree_world(machine)
    kept = found.read_queue(engine, REPOSITORY)
    tracker.down = {"task", "blockers", "epic_members"}
    for event, payload in (("issues", {"issue": {"number": 1}}), ("issue_dependencies", {"blocked_issue": {"number": 2}}),
                           ("sub_issues", {"parent_issue": {"number": 10}})):
        hook(found, event, **payload)
    assert found.trees[REPOSITORY] == kept


# ---- the queue stands still

def resting(engine, number):
    Journal(engine.repository, number, engine.state).append({"step": "worker", "result": "done", "head": "h1", "source": "role"})
    return Outcome(Wait("owner"), None, "")


def stalled(machine, queue=""):
    """A repository whose tasks, once stepped, rest on an event (no question, no running agent); `lost` makes a task that never starts."""
    machine.set(f"[queue]\nparallel = 1\n{queue}[daemon]\nidle_notice = 900\n")
    machine.behaviour = resting


def lost(found):
    """The daemon forgets to wake what it finds: a task that never began and is never stepped, with a free slot."""
    found.wake = lambda *args: None
    return found


def idle_entries(machine):
    return [e for e in Journal(REPOSITORY, 0, machine.state).read() if e.get("asked", "").startswith(daemon.IDLE)]


def test_stall_posts_one_notice(machine):
    stalled(machine)
    machine.tracker.add(1)
    found = lost(machine.daemon())
    found.tick()
    assert machine.calls == []
    machine.time += 899
    found.tick()
    assert idle_entries(machine) == []              # not yet idle_notice seconds
    machine.time += 2
    found.tick()
    machine.time += 500
    found.tick()
    [entry] = idle_entries(machine)
    assert entry["options"] == {} and entry["head"] is None and entry["source"] == "daemon" and entry["reason"]
    assert inbox.open_ask(Journal(REPOSITORY, 0, machine.state).read()) == entry


def test_start_clears_the_notice(machine):
    stalled(machine)
    machine.tracker.add(1)
    found = lost(machine.daemon())
    found.tick()
    machine.time += 1000
    found.tick()
    assert len(idle_entries(machine)) == 1
    del found.wake
    machine.tracker.add(2)
    machine.time += 100
    found.tick()
    assert machine.calls == [2]
    notices = Journal(REPOSITORY, 0, machine.state).read()
    assert notices[-1] == {**notices[-1], "step": "daemon", "result": "moving", "source": "daemon"}
    assert inbox.open_ask(notices) is None


def test_a_restarted_daemon_neither_repeats_nor_leaves_the_notice(machine):
    stalled(machine)
    machine.tracker.add(1)
    found = lost(machine.daemon())
    found.tick()
    machine.time += 1000
    found.tick()
    again = lost(machine.daemon())
    again.tick()
    machine.time += 1000
    again.tick()
    assert len(idle_entries(machine)) == 1          # the open one is seen, not posted again


def asking(engine, number):
    Journal(engine.repository, number, engine.state).append({"asked": "merge?", "options": {}, "head": "h1", "source": "daemon"})
    return Outcome(Wait("owner"), None, "")


@pytest.mark.parametrize("case", ["blocker", "answer", "slot", "pause", "resting"])
def test_busy_or_waiting_is_no_stall(machine, case):
    stalled(machine, "mode = \"pause\"\n" if case == "pause" else "")
    machine.tracker.add(1)
    if case == "blocker":
        machine.tracker.add(9, status="other")
        machine.tracker.blocks[1] = [9]
    if case == "answer":
        machine.behaviour = asking
    if case == "slot":
        machine.behaviour = machine.script          # the agent of task 1 runs and holds the one slot; task 2 waits
        machine.tracker.add(2)
    found = machine.daemon()
    for _ in range(4):
        found.tick()
        machine.time += 1000
    assert idle_entries(machine) == []


def test_idle_notice_zero_is_off(machine):
    stalled(machine)
    machine.set("[queue]\nparallel = 1\n[daemon]\nidle_notice = 0\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    for _ in range(3):
        machine.time += 5000
        found.tick()
    assert idle_entries(machine) == []


def test_slow_poll_logged(machine):
    from vataga.adapters.github.issues_transport import Stats
    stats = Stats(clock=lambda: machine.time)
    for outcome in ("200", "200", "304"):
        stats.record(outcome)
    logged = []
    found = machine.daemon(stats=stats)
    found.log = logged.append
    original = machine.tracker.queue_candidates

    def slow():
        machine.time += 75
        return original()

    machine.tracker.queue_candidates = slow
    found.tick()
    [line] = [text for text in logged if "poll took" in text]
    assert "75s" in line and "'200': 2" in line and "'304': 1" in line
    machine.tracker.queue_candidates = original
    machine.time += 1000
    found.tick()
    assert len([text for text in logged if "poll took" in text]) == 1     # a quick poll says nothing


# ---- a restart keeps the facts of the tasks whose list row did not change

def restarted_world(machine, count=3):
    """A daemon that read `count` queued tasks and saved its facts, and a new one over that file with an empty tracker call list."""
    machine.tracker = tracker = TreeTracker()
    for number in range(1, count + 1):
        tracker.add(number)
    tracker.queued = list(range(1, count + 1))
    machine.set("[queue]\nparallel = 5\n[daemon]\npoll_interval = 60\nquiet_poll_interval = 300\n")
    first = machine.daemon()
    first.tick()
    machine.time += 61
    first.tick()
    assert all(first.known[f"{REPOSITORY}#{n}"].facts is not None for n in tracker.queued)
    first.save_facts()
    tracker.calls.clear()
    machine.time += 1000                                    # long after every read: the quiet interval is over
    return tracker, machine.daemon()


def task_reads(tracker):
    return [call for call in tracker.calls if call[0] in ("task", "blockers")]


def test_restart_reads_no_unchanged_task(machine):
    tracker, again = restarted_world(machine)
    again.tick()
    assert task_reads(tracker) == []
    assert all(again.known[f"{REPOSITORY}#{n}"].facts is not None for n in (1, 2, 3))


def test_restart_reads_a_changed_row(machine):
    tracker, again = restarted_world(machine)
    tracker.add(2, updated="later")
    again.tick()
    assert {call[1] for call in task_reads(tracker)} == {2}


def test_restart_reads_tasks_waiting_on_checks(machine):
    tracker, again = restarted_world(machine)
    reference = f"{REPOSITORY}#2"
    stored = again.stored.references[reference]
    again.stored.references[reference] = replace(stored, facts=replace(stored.facts, checks="pending"))
    again.tick()
    assert {call[1] for call in task_reads(tracker)} == {2}


def test_restart_does_not_read_every_task_in_one_later_tick(machine):
    tracker, again = restarted_world(machine, count=40)
    again.tick()
    machine.time += 150                                     # half way through the quiet interval after the restart
    again.tick()
    read = {call[1] for call in task_reads(tracker)}
    assert 0 < len(read) < 40


# ---- slots count agents: a fork's branches are agents of one reference

class Fork:
    """Task 1 is a fork of the branches `a` and `b`, answered as `run.step` answers: a finished agent is recorded first (one per call),
    else the next unstarted branch is launched (`more`: another stays launchable), else a wait. A recorded branch of `longer` starts
    one more node. Any other task is `Machine.script`."""

    def __init__(self, machine, longer=()):
        self.machine, self.nodes = machine, {"a": ["a"], "b": ["b"]}
        for branch in longer:
            self.nodes[branch].append(f"{branch} again")
        self.during = lambda: None          # runs inside the step, after it looked at its agents
        machine.by_ref = self

    def __call__(self, engine, ref):
        if ref.id != "1":
            return self.machine.script(engine, int(ref.id))
        journal, agent = Journal(engine.repository, 1, engine.state), self.machine.agent
        entries = journal.read()
        begun, done = run.unfinished(entries), {e["step"] for e in entries if "step" in e}
        for (node, token), started in begun.items():
            if agent.poll(started[-1]["handle"]) != RUNNING:
                journal.append({"step": node, "token": token, "result": "go", "source": "role"})
                done.add(node)
                return Outcome(Step(node), "go", tokens=self.tokens(done))
        left = [(node, branch) for branch, nodes in self.nodes.items() if (branch, branch) not in begun
                for node in [next((n for n in nodes if n not in done), None)] if node and (node, branch) not in begun]
        self.during()
        if not left:
            return Outcome(Wait("agents"), None, "agents are running", tokens=self.tokens(done))
        node, branch = left[0]
        journal.append({"started": node, "token": branch, "handle": node, "source": "engine"})
        agent.state[node] = RUNNING
        return Outcome(Step(node), "started", more=len(left) > 1, tokens=self.tokens(done))

    def tokens(self, done):
        return sum(not set(nodes) <= done for nodes in self.nodes.values()) or 1

    def started(self):
        return [e["started"] for e in self.machine.journal(1).read() if "started" in e]


def forked(machine, parallel, tasks=(1,), **options):
    machine.set(f"[queue]\nparallel = {parallel}\n[daemon]\nsafety_interval = 100000000\n")
    for number in tasks:
        machine.tracker.add(number)
    return Fork(machine, **options), machine.daemon()


def test_two_running_agents_of_one_reference_take_two_slots(machine):
    fork, found = forked(machine, 2)
    found.tick()
    assert fork.started() == ["a", "b"] and found.flying == {f"{REPOSITORY}#1": 2}
    machine.tracker.add(2)
    poll_again(machine, found)
    assert 2 not in machine.calls


def test_a_second_branch_is_started_when_a_slot_is_free(machine):
    fork, found = forked(machine, 3, tasks=(1, 2))
    found.tick()
    assert fork.started() == ["a", "b"] and 2 in machine.calls


def test_with_one_slot_the_second_branch_waits_for_the_first(machine):
    fork, found = forked(machine, 1)
    found.tick()
    found.tick()
    assert fork.started() == ["a"] and machine.calls == [1]
    assert list(found.woken) == [f"{REPOSITORY}#1"]         # the other branch waits for a slot, it is not forgotten
    machine.agent.state["a"] = FINISHED
    found.tick()
    assert fork.started() == ["a", "b"]


def test_the_drop_rule_still_holds_with_one_token(machine):
    machine.set("[queue]\nparallel = 3\n")
    machine.tracker.add(1)
    found = machine.daemon()
    found.tick()
    found.wake(f"{REPOSITORY}#1", "again")
    found.tick()
    assert machine.calls == [1] and not found.woken


def test_an_exit_of_one_of_two_agents_wakes_the_reference(machine):
    fork, found = forked(machine, 2)
    found.tick()
    machine.agent.state["a"] = FINISHED
    found.tick()
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["a"]
    assert found.flying == {f"{REPOSITORY}#1": 1}


def test_a_recorded_branch_goes_on_while_the_other_agent_runs(machine):
    fork, found = forked(machine, 2, longer=("a",))
    found.tick()
    machine.agent.state["a"] = FINISHED
    found.tick()
    assert fork.started() == ["a", "b", "a again"]


def test_an_agent_that_exits_during_a_step_of_its_reference_still_wakes_it(machine):
    fork, found = forked(machine, 2)
    fork.during = lambda: machine.agent.state.update(a=FINISHED) if "a" in machine.agent.state else None
    found.tick()
    found.tick()
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["a"]


def test_after_a_restart_an_exit_of_one_of_two_agents_wakes_the_reference(machine):
    fork, found = forked(machine, 2)
    found.tick()
    restarted = machine.daemon()
    restarted.tick()
    machine.agent.state["a"] = FINISHED
    restarted.tick()
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["a"]


def test_a_second_branch_that_cannot_start_is_not_stepped_over_and_over(machine):
    machine.set("[queue]\nparallel = 3\n")
    machine.tracker.add(1)

    def not_ready(engine, ref):
        machine.journal(1).append({"started": "a", "token": "a", "handle": "a", "source": "engine"}) if len(machine.calls) == 1 else None
        machine.agent.state["a"] = RUNNING
        if len(machine.calls) == 1:
            return Outcome(Step("a"), "started", more=True, tokens=2)
        return Outcome(Wait("b"), None, "no model", more=True, tokens=2)

    machine.by_ref = not_ready
    found = machine.daemon()
    found.tick()
    assert machine.calls == [1, 1]


def test_takes_slot_false_references_run_whatever_the_slots_say(machine, prs):
    machine.set("[queue]\nparallel = 2\n" + PR_WORKFLOW + "takes_slot = false\n")
    machine.tracker.add(1)
    fork = Fork(machine)
    machine.by_ref = lambda engine, ref: fork(engine, ref) if ref.workflow == "task" else Outcome(Wait("x"))
    found = machine.daemon()
    found.tick()
    assert fork.started() == ["a", "b"]
    prs.found = [(3, "v1")]
    poll_again(machine, found)
    assert f"{REPOSITORY}#pr-3" in machine.refs


SCHEDULED = '[queue]\nmode = "schedule"\nschedule = ["09:00-17:00"]\nparallel = 3\n[daemon]\nsafety_interval = 100000000\n'


def held_after_the_first_branch(machine, hold, **options):
    """A fork whose branch `a` is started, while `hold` stops new starts during that very step."""
    fork, found = forked(machine, 3, **options)
    machine.set(SCHEDULED)
    found = machine.daemon()
    fork.during = lambda: hold(machine, found) if not fork.started() else None
    found.tick()
    found.tick()
    found.tick()
    return fork, found


def close_window(machine, found):
    machine.clock_now = datetime(2026, 12, 4, 20, 0)


def pause(machine, found):
    machine.set('[queue]\nmode = "pause"\nparallel = 3\n')
    found.reload()          # as the next tick does before it harvests the step


def drain(machine, found):
    found.moved_to = "c2"


@pytest.mark.parametrize("hold", [pause, close_window, drain])
def test_a_fork_starts_no_further_branch_while_nothing_new_may_start(machine, hold):
    fork, found = held_after_the_first_branch(machine, hold)
    found.wake(f"{REPOSITORY}#1", "inbox answer")
    found.tick()
    assert fork.started() == ["a"] and machine.calls == [1]


def test_the_held_branch_starts_when_the_window_opens(machine):
    fork, found = held_after_the_first_branch(machine, close_window)
    machine.clock_now = datetime(2026, 12, 4, 12, 0)
    found.tick()
    assert fork.started() == ["a", "b"]


def test_a_finished_branch_is_recorded_under_a_hold_and_nothing_is_launched(machine):
    fork, found = held_after_the_first_branch(machine, close_window, longer=("a",))
    machine.agent.state["a"] = FINISHED
    found.tick()
    found.tick()
    assert [e["step"] for e in machine.journal(1).read() if "step" in e] == ["a"]
    assert fork.started() == ["a"] and machine.calls == [1, 1]
    assert [engine.hold for engine in machine.engines] == [False, True]


def test_an_outcome_that_counted_no_tokens_keeps_the_last_count(machine):
    fork, found = forked(machine, 3)
    found.tick()
    found.settle(f"{REPOSITORY}#1", Outcome(Wait("busy"), None, "another step of this reference is running", tokens=0))
    assert found.known[f"{REPOSITORY}#1"].tokens == 2
