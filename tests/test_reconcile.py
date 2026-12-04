#!/usr/bin/env python3
"""`singlepane reconcile`: every live subject re-checked through events, the timer that runs it and the detection of
a machine that slept through its interval (SP-27)."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_run_events as base  # noqa: E402
from singlepane import cli  # noqa: E402
from singlepane.adapters.github import watch  # noqa: E402
from singlepane.core import controls, events, kanban_run, queue_intents, reconcile, run_events  # noqa: E402
from singlepane.settings import config  # noqa: E402

# `hermes cron list` as the real command printed it for a job with a schedule of 15 minutes (colour codes removed).
LISTED = """
┌─────────────────────────────────────────────────────────────────────────┐
│                         Scheduled Jobs (profile: claude-personal)       │
└─────────────────────────────────────────────────────────────────────────┘

  268bc5c76ae6 [paused]
    Name:      other-job
    Schedule:  every 5m
    Repeat:    ∞

  1a2b3c4d5e6f [active]
    Name:      harness-tick
    Schedule:  every 15m
    Repeat:    ∞
    Next run:  None
    Deliver:   local
    Script:    harness-reconcile.sh
"""
NO_JOBS = "No scheduled jobs in profile 'claude-personal'.\nCreate one with 'hermes cron create ...'\n"


class Reconciling(base.Setup):
    def run_reconcile(self, generation, queue=(), **kw):
        handlers = self.handlers(**kw)
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, generation, queue=queue)
        run_events.dispatch([self.project], lambda repo: self.state_dir, handlers.table(), self.sent.append)
        return handlers

    def kinds(self):
        return [record["kind"] for record in events.read(self.state_dir)[0]]


class Generations(Reconciling):
    def test_a_second_generation_checks_the_same_run_again(self):
        self.start()
        self.board_set("t_1", "running")
        self.run_reconcile("g1")
        self.run_reconcile("g2")
        self.assertEqual(self.kinds().count("reconcile.subject"), 2)
        self.assertEqual(self.kinds().count("run.resume"), 2)

    def test_the_same_generation_checks_it_once(self):
        self.start()
        self.board_set("t_1", "running")
        self.run_reconcile("g1")
        self.run_reconcile("g1")
        self.assertEqual((self.kinds().count("reconcile.subject"), self.kinds().count("run.resume")), (1, 1))

    def test_each_reconcile_gets_a_new_generation_by_itself(self):
        self.start()
        self.board_set("t_1", "running")
        first = run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir)
        second = run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir)
        self.assertEqual((len(first), len(second)), (1, 1))
        self.assertNotEqual(first[0]["data"]["generation"], second[0]["data"]["generation"])


class LostEvents(Reconciling):
    def test_a_pr_that_was_merged_without_its_event_is_found_by_the_reconcile(self):
        s = self.start()
        self.board_set("t_1", "done")
        self.run_reconcile("g1", pr_view=lambda repo, url: {"state": "OPEN", "headRefOid": "a" * 40})
        self.assertEqual(self.run_phase(), "PR_OPEN")
        self.assertNotIn("pr.merged", self.kinds())      # no event told that the PR was merged
        self.run_reconcile("g2", pr_view=lambda repo, url: {"state": "MERGED", "headRefOid": "a" * 40})
        self.assertEqual((self.run_phase(), s["id"]), ("MERGED", "nt-7"))
        self.assertEqual(self.tracker.moves[-1], (7, "deployed-for-testing"))

    def test_a_board_task_finished_without_its_event_is_found_by_the_reconcile(self):
        self.start()
        self.board_set("t_1", "done")
        self.run_reconcile("g1")
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))


class QueuedEntries(Reconciling):
    ENTRIES = [{"kind": "card", "project": "p", "number": 9}, {"kind": "epic", "project": "p", "name": "Big"},
               {"kind": "card", "project": "other", "number": 1}]

    def test_every_queued_entry_of_the_projects_gets_a_reconcile_event_of_no_run(self):
        appended = run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, "g1", queue=self.ENTRIES)
        self.assertEqual([(e["kind"], e["subject"], e["run"]) for e in appended],
                         [("reconcile.subject", "queue:card:9", None), ("reconcile.subject", "queue:epic:Big", None)])
        self.assertEqual(appended[0]["data"]["entry"], self.ENTRIES[0])

    def test_a_queued_entry_is_handled_and_changes_no_run(self):
        self.start()
        self.board_set("t_1", "running")
        self.run_reconcile("g1", queue=self.ENTRIES[:2], entry_closed=lambda project, entry: False,
                           drop_entry=lambda entry: None)
        self.assertEqual(self.run_phase(), "RUNNING")
        self.assertEqual(events.retries(self.state_dir), {})
        self.assertTrue(all(events.is_done(self.state_dir, e["id"]) for e in events.read(self.state_dir)[0]))

    def test_a_card_that_closed_between_two_reconciles_leaves_the_queue_at_the_second(self):
        closed, dropped = set(), []
        kw = dict(entry_closed=lambda project, entry: entry["number"] in closed, drop_entry=dropped.append)
        self.run_reconcile("g1", queue=self.ENTRIES[:1], **kw)
        self.assertEqual(dropped, [])
        closed.add(9)                       # the source changed after the first reconcile
        self.run_reconcile("g2", queue=self.ENTRIES[:1], **kw)
        self.assertEqual(dropped, [self.ENTRIES[0]])

    def test_an_open_card_stays_and_an_epic_is_not_looked_up(self):
        looked, dropped = [], []
        self.run_reconcile("g1", queue=self.ENTRIES[:2], entry_closed=lambda p, e: looked.append(e) or False,
                           drop_entry=dropped.append)
        self.assertEqual((looked, dropped), ([self.ENTRIES[0]], []))

    def test_an_unreachable_source_keeps_the_entry_and_the_event_is_handled(self):
        def down(project, entry):
            raise OSError("tracker down")
        dropped = []
        self.run_reconcile("g1", queue=self.ENTRIES[:1], entry_closed=down, drop_entry=dropped.append)
        self.assertEqual(dropped, [])
        self.assertEqual(events.retries(self.state_dir), {})

    def test_a_second_generation_checks_the_entry_again(self):
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, "g1", queue=self.ENTRIES[:1])
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, "g2", queue=self.ENTRIES[:1])
        self.assertEqual(self.kinds(), ["reconcile.subject"] * 2)


class Command:
    """`singlepane reconcile` is the pass the old timer ran, under the tick's lock, with the same stop on a merge into
    this checkout."""

    @staticmethod
    def call(tmp_path, **kw):
        def run(machine, notify, dry_run, mode_file, lock_fd=None, **more):
            with mock.patch.object(cli, "notifier", return_value=lambda text: None):
                return cli.run_reconcile(machine, str(tmp_path / "machine.toml"), **kw)
        return run


def test_the_command_plans_and_starts_ready_cards_like_the_tick_did(tmp_path, monkeypatch):
    import test_tick_reexec as ticks
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "lock"))
    tick = ticks.Tick(tmp_path)
    tick.run(lambda *a, **kw: {}, call=Command.call(tmp_path))
    assert [e for e in tick.events if e[0] == "card"] == [("card", "a"), ("card", "b")]
    assert tick.alarms == [] and tick.execs == []


def test_the_command_stops_and_restarts_when_a_delivery_merged_into_this_checkout(tmp_path, monkeypatch):
    import test_tick_reexec as ticks
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "lock"))
    tick = ticks.Tick(tmp_path)
    seen = []

    def sweep(*a, stop=None, **kw):
        seen.append(stop())
        tick.move(tick.own_repo)
        seen.append(stop())
        return {"r0": "MERGED"}
    tick.run(sweep, call=Command.call(tmp_path))
    assert seen == [False, True]
    assert len(tick.execs) == 1
    assert [e for e in tick.events if e[0] in ("plan", "card")] == []


def test_the_command_gives_the_sweep_the_queue_and_the_closed_card_check(tmp_path, monkeypatch):
    import test_tick_reexec as ticks
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "lock"))
    tick = ticks.Tick(tmp_path)
    given = {}
    tick.run(lambda *a, **kw: given.update(kw) or {}, call=Command.call(tmp_path))
    assert [e["number"] for e in given["queue"]] == [1, 1]
    assert given["entry_closed"] is cli.queue_closed
    given["drop_entry"](given["queue"][0])
    assert queue_intents.load(queue_intents.of_machine(tick.controls_file)) == given["queue"][1:]


def test_the_command_gives_the_sweep_a_queue_the_enqueue_action_adds_to(tmp_path, monkeypatch):
    import test_tick_reexec as ticks
    from types import SimpleNamespace
    from singlepane.core import queue_store
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "lock"))
    tick = ticks.Tick(tmp_path)
    given = {}
    tick.run(lambda *a, **kw: given.update(kw) or {}, call=Command.call(tmp_path))
    given["enqueue"](SimpleNamespace(name="p"), "pr_fix", 5)
    given["enqueue"](SimpleNamespace(name="p"), "pr_fix", 5)        # the same entry twice is one
    entries = queue_store.Store(queue_store.path_of(tick.controls_file)).entries()
    assert [(e["kind"], e["project"], e["ref"], e["state"]) for e in entries if e["kind"] == "pr_fix"] == [("pr_fix", "p", 5, "queued")]


def test_the_command_does_nothing_while_another_pass_holds_the_lock(tmp_path, monkeypatch):
    import fcntl
    import test_tick_reexec as ticks
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "lock"))
    held = os.open(tmp_path / "lock", os.O_WRONLY | os.O_CREAT)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        tick = ticks.Tick(tmp_path)
        assert tick.run(lambda *a, **kw: {}, call=Command.call(tmp_path)) == 0
        assert tick.events == []
    finally:
        os.close(held)


def test_a_card_is_closed_when_the_planning_port_says_so(monkeypatch):
    def port(state):
        return SimpleNamespace(card=lambda number: SimpleNamespace(takeable=state[0], why=state[1]))
    project = SimpleNamespace(name="p")
    for state, closed in (((False, "closed"), True), ((True, None), False), ((False, "blocked"), False)):
        monkeypatch.setattr(cli.planning, "build_port", lambda p, state=state: port(state))
        assert cli.queue_closed(project, {"number": 1}) is closed

    def none(p):
        raise cli.planning.PortError("no port")
    monkeypatch.setattr(cli.planning, "build_port", none)
    assert cli.queue_closed(project, {"number": 1}) is False


def test_the_dropper_removes_only_its_entry(tmp_path):
    path = tmp_path / "controls.json"
    entries = [{"kind": "card", "project": "p", "number": n} for n in (1, 2)]
    queue_intents.save(queue_intents.of_machine(path), entries, now=0.0)
    cli.queue_dropper(path)(entries[0])
    assert queue_intents.load(queue_intents.of_machine(path)) == entries[1:]


class Timer(base.Setup):
    def test_the_schedule_is_read_back_from_the_job_list(self):
        self.assertEqual(reconcile.read_schedule(LISTED), "every 15m")

    def test_no_job_reads_back_as_none(self):
        self.assertIsNone(reconcile.read_schedule(NO_JOBS))
        self.assertIsNone(reconcile.read_schedule(LISTED.replace("harness-tick", "tick-x")))

    def test_the_schedule_text_of_an_interval(self):
        self.assertEqual(reconcile.schedule_text(15), "every 15m")
        self.assertEqual(reconcile.schedule_text(1), "every 1m")

    def runner(self, listing, edited=None):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[:3] == ["hermes", "cron", "list"]:
                return subprocess.CompletedProcess(argv, 0, listing, "")
            if edited is not None and argv[:3] == ["hermes", "cron", "edit"]:
                return subprocess.CompletedProcess(argv, edited, "", "no such job")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return run, calls

    def test_a_job_on_another_schedule_is_edited_to_the_interval_and_the_reconcile_script(self):
        run, calls = self.runner(LISTED)
        self.assertTrue(reconcile.sync_timer(30, run=run))
        self.assertEqual(calls[-1], ["hermes", "cron", "edit", "harness-tick", "--schedule", "every 30m",
                                     "--script", reconcile.SCRIPT_NAME])

    def test_a_job_already_on_the_schedule_is_left_alone(self):
        run, calls = self.runner(LISTED)
        self.assertFalse(reconcile.sync_timer(15, run=run))
        self.assertEqual([c[2] for c in calls], ["list"])

    def test_a_missing_job_is_an_error_not_a_silent_skip(self):
        run, _ = self.runner(NO_JOBS)
        with pytest.raises(reconcile.TimerError, match="harness-tick"):
            reconcile.sync_timer(15, run=run)

    def test_a_failed_edit_is_an_error(self):
        run, _ = self.runner(LISTED, edited=1)
        with pytest.raises(reconcile.TimerError, match="no such job"):
            reconcile.sync_timer(30, run=run)

    def test_the_timer_command_applies_the_interval_of_the_machine(self):
        machine = SimpleNamespace(reconcile_every=30)
        with mock.patch.object(reconcile, "sync_timer", return_value=True) as sync, \
                mock.patch.object(reconcile, "install_script") as install, mock.patch("builtins.print") as shown:
            self.assertEqual(cli.run_timer(machine, show=False), 0)
        sync.assert_called_once_with(30)
        install.assert_called_once_with()
        shown.assert_called_with("harness-tick: every 30m")

    def test_the_timer_command_shows_the_schedule_it_reads_back(self):
        with mock.patch.object(reconcile, "current_schedule", return_value="every 15m"), mock.patch("builtins.print") as shown:
            self.assertEqual(cli.run_timer(SimpleNamespace(reconcile_every=15, projects={}), show=True), 0)
        shown.assert_called_with("harness-tick: every 15m (wanted every 15m)")

    def test_the_script_the_job_runs_calls_reconcile(self):
        text = reconcile.script_text()
        self.assertTrue(text.startswith("#!/bin/sh"))
        self.assertIn("singlepane reconcile", text)
        self.assertNotIn("tick", text)

    def test_the_interval_is_a_setting_of_the_machine_from_one_minute_to_a_day(self):
        self.assertEqual(config.check_reconcile_every(15), 15)
        for bad in (0, 1441, "15", 1.5, True, None):
            with pytest.raises(config.ConfigError):
                config.check_reconcile_every(bad)
        self.assertEqual({f.name: f.default for f in __import__("dataclasses").fields(config.Machine)}["reconcile_every"], 15)


class Sleep(base.Setup):
    def test_a_gap_over_twice_the_interval_is_overdue(self):
        self.assertTrue(reconcile.overdue(1000, 1000 + 2 * 15 * 60 + 1, 15))

    def test_a_gap_of_exactly_twice_the_interval_is_not(self):
        self.assertFalse(reconcile.overdue(1000, 1000 + 2 * 15 * 60, 15))

    def test_no_reconcile_before_is_not_a_gap(self):
        self.assertFalse(reconcile.overdue(None, 10 ** 9, 15))

    def test_the_time_of_a_reconcile_is_kept_and_read_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name:
            machine = Path(name) / "machine.toml"
            self.assertIsNone(reconcile.last(machine))
            reconcile.record(machine, 1234.5)
            self.assertEqual(reconcile.last(machine), 1234.5)
            (Path(name) / "reconcile.json").write_text("{torn")
            self.assertIsNone(reconcile.last(machine))

    def test_the_watch_reconciles_at_once_after_a_gap_over_twice_the_interval(self):
        clock, fired, slept = [10_000.0], [], []
        feeds = SimpleNamespace(check=lambda get, fire: 60)
        with mock.patch.object(watch, "Feeds", return_value=feeds), mock.patch.object(watch, "urls", return_value=[]), \
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"), mock.patch.object(watch, "scheduled_poll"):
            def sleep(seconds):
                slept.append(seconds)
                clock[0] += 3 * 15 * 60 if len(slept) == 1 else seconds       # the machine slept through the first one
                if len(slept) == 3:
                    raise StopIteration
            machine = SimpleNamespace(reconcile_every=15, projects={})
            with pytest.raises(StopIteration):
                watch.run(machine, sleep=sleep, config="/c/machine.toml", clock=lambda: clock[0],
                          last=lambda path: fired[-1] if fired else 10_000.0,
                          reconcile_now=lambda: fired.append(clock[0]))
        assert fired == [10_000.0 + 3 * 15 * 60]

    def test_the_reconcile_after_a_gap_precedes_the_poll_of_the_wake_up(self):
        clock, order = [10_000.0], []

        def check(get, fire):
            order.append("check")
            return 60
        feeds = SimpleNamespace(check=check)
        with mock.patch.object(watch, "Feeds", return_value=feeds), mock.patch.object(watch, "urls", return_value=[]), \
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"), mock.patch.object(watch, "scheduled_poll"), \
                mock.patch.object(watch.pr_events, "poll_all", return_value=True):
            def sleep(seconds):
                order.append("sleep")
                clock[0] += 3 * 15 * 60
                if order.count("sleep") == 2:
                    raise StopIteration
            machine = SimpleNamespace(reconcile_every=15, projects={})
            with pytest.raises(StopIteration):
                watch.run(machine, sleep=sleep, config="/c/machine.toml", clock=lambda: clock[0],
                          last=lambda path: clock[0] if "reconcile" in order else 10_000.0,
                          reconcile_now=lambda: order.append("reconcile"))
        assert order[:4] == ["check", "sleep", "reconcile", "check"]

    def test_the_reconcile_at_the_start_precedes_the_url_lookup_and_the_poll(self):
        order = []

        def urls(machine, missing):
            order.append("urls")                       # the repository lookup runs `gh repo view`
            return []

        def check(get, fire):
            order.append("check")
            return 60
        with mock.patch.object(watch, "Feeds", return_value=SimpleNamespace(check=check)), mock.patch.object(watch, "urls", urls), \
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"), mock.patch.object(watch, "scheduled_poll"), \
                mock.patch.object(watch.pr_events, "poll_all", return_value=True):
            def sleep(seconds):
                raise StopIteration
            with pytest.raises(StopIteration):
                watch.run(SimpleNamespace(reconcile_every=15, projects={}), sleep=sleep, config="/c/machine.toml",
                          clock=lambda: 10_000.0 + 3 * 15 * 60, last=lambda path: 10_000.0,
                          reconcile_now=lambda: order.append("reconcile"))
        assert order == ["reconcile", "urls", "check"]

    def test_the_watch_does_not_reconcile_inside_the_interval(self):
        clock, fired = [10_000.0], []
        feeds = SimpleNamespace(check=lambda get, fire: 60)
        with mock.patch.object(watch, "Feeds", return_value=feeds), mock.patch.object(watch, "urls", return_value=[]), \
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"), mock.patch.object(watch, "scheduled_poll"):
            def sleep(seconds):
                clock[0] += seconds
                if clock[0] > 10_300:
                    raise StopIteration
            with pytest.raises(StopIteration):
                watch.run(SimpleNamespace(reconcile_every=15, projects={}), sleep=sleep, config="/c/machine.toml",
                          clock=lambda: clock[0], last=lambda path: 10_000.0, reconcile_now=lambda: fired.append(1))
        assert fired == []
