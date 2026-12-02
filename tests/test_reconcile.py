#!/usr/bin/env python3
"""`singlepane reconcile`: every live subject re-checked through events, the timer that runs it and the detection of
a machine that slept through its interval (SP-27)."""
import json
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
from singlepane.core import events, kanban_run, reconcile, run_events  # noqa: E402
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
        self.run_reconcile("g1", queue=self.ENTRIES[:2])
        self.assertEqual(self.run_phase(), "RUNNING")
        self.assertEqual(events.retries(self.state_dir), {})
        self.assertTrue(all(events.is_done(self.state_dir, e["id"]) for e in events.read(self.state_dir)[0]))

    def test_a_second_generation_checks_the_entry_again(self):
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, "g1", queue=self.ENTRIES[:1])
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, "g2", queue=self.ENTRIES[:1])
        self.assertEqual(self.kinds(), ["reconcile.subject"] * 2)


class Command(base.Setup):
    def machine(self):
        return SimpleNamespace(projects={"p": self.project}, event_workers=1, owner_channel=None, language={},
                               reconcile_every=15)

    def run_command(self, tmp, queue=()):
        controls = tmp / "controls.json"
        controls.write_text(json.dumps({"queue": list(queue)}))
        with mock.patch.multiple(cli, state_dir_of=lambda repo: self.state_dir, tracker_for=lambda project: self.tracker), \
                mock.patch.object(cli, "notifier", return_value=self.sent.append), \
                mock.patch.object(kanban_run, "gh_open_pr", self.open_pr), \
                mock.patch.object(kanban_run, "latest_of", return_value="master"), mock.patch("builtins.print") as shown:
            code = cli.run_reconcile(self.machine(), str(tmp / "machine.toml"))
        return code, [call.args[0] for call in shown.call_args_list]

    def test_the_command_checks_every_run_and_queued_entry_and_dispatches(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            self.start()
            self.board_set("t_1", "running")
            code, shown = self.run_command(tmp, [{"kind": "card", "project": "p", "number": 9}])
            self.assertEqual((code, shown), (0, []))
            subjects = sorted(e["subject"] for e in events.read(self.state_dir)[0] if e["kind"] == "reconcile.subject")
            self.assertEqual(subjects, ["card:7", "queue:card:9"])
            self.assertIsNotNone(reconcile.last(tmp / "machine.toml"))      # the time of this reconcile is kept

    def test_the_command_starts_no_card_and_runs_no_planning(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name, mock.patch.object(cli, "doctor_pass") as doctor:
            self.run_command(Path(name))
            doctor.assert_not_called()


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
            self.assertEqual(cli.run_timer(SimpleNamespace(reconcile_every=15), show=True), 0)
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
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"):
            def sleep(seconds):
                slept.append(seconds)
                clock[0] += 3 * 15 * 60 if len(slept) == 1 else seconds       # the machine slept through the first one
                if len(slept) == 3:
                    raise StopIteration
            machine = SimpleNamespace(reconcile_every=15)
            with pytest.raises(StopIteration):
                watch.run(machine, sleep=sleep, config="/c/machine.toml", now=lambda: clock[0],
                          last=lambda path: fired[-1] if fired else 10_000.0,
                          reconcile_now=lambda: fired.append(clock[0]))
        assert fired == [10_000.0 + 3 * 15 * 60]

    def test_the_watch_does_not_reconcile_inside_the_interval(self):
        clock, fired = [10_000.0], []
        feeds = SimpleNamespace(check=lambda get, fire: 60)
        with mock.patch.object(watch, "Feeds", return_value=feeds), mock.patch.object(watch, "urls", return_value=[]), \
                mock.patch.object(watch, "github_get"), mock.patch.object(watch, "gh_token"):
            def sleep(seconds):
                clock[0] += seconds
                if clock[0] > 10_300:
                    raise StopIteration
            with pytest.raises(StopIteration):
                watch.run(SimpleNamespace(reconcile_every=15), sleep=sleep, config="/c/machine.toml",
                          now=lambda: clock[0], last=lambda path: 10_000.0, reconcile_now=lambda: fired.append(1))
        assert fired == []
