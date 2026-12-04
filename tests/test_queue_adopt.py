#!/usr/bin/env python3
"""`queue adopt colleague-reviews`: the cron job is paused and read back as paused, then `colleague_review` is named in
the sources, then the job is removed; a pause that does not read back changes nothing; pending drafts stay; a second run
changes nothing."""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.adapters.github import colleague_reviews  # noqa: E402
from singlepane.settings import config  # noqa: E402

JOB = "pr-review-colleagues"
MACHINE = ('[pools.c]\nclient = "claude"\n[defaults.workflow.colleague_review]\nrole = "roles/review.md"\n'
           '[projects.alpha]\nrepo = "/a"\nkey = "A"\ndelivery = "push"\n'
           '[projects.beta]\nrepo = "/b"\nkey = "B"\ndelivery = "push"\n[projects.beta.workflow.queue]\nsources = ["card", "pr_fix"]\n')


class Adopt(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.machine = self.dir / "machine.toml"
        self.machine.write_text(MACHINE)
        self.machine.chmod(0o600)
        self.jobs = self.dir / "jobs.json"
        self.drafts = self.dir / "drafts" / "pending.json"
        self.set_job("scheduled")
        self.calls, self.crash_on, self.pause_sticks = [], None, True
        patches = [mock.patch.object(cli, "CRON_JOBS_FILE", self.jobs), mock.patch.object(cli.subprocess, "run", self.hermes),
                   mock.patch.object(colleague_reviews, "DRAFTS", self.drafts)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def set_job(self, state):
        jobs = [{"name": "harness-tick", "state": "scheduled", "enabled": True}]
        if state != "absent":
            jobs.append({"name": JOB, "state": state, "enabled": state != "paused", "prompt": "role"})
        self.jobs.write_text(json.dumps({"jobs": jobs}))

    def hermes(self, argv, **kwargs):
        verb = argv[2]
        self.calls.append(("cron", verb, self.sources_named()))
        if verb == self.crash_on:
            raise RuntimeError("crash")
        if verb == "pause" and self.pause_sticks:
            self.set_job("paused")
        if verb == "remove":
            self.set_job("absent")
        return mock.Mock(returncode=0, stdout="", stderr="")

    def sources_named(self):
        return any(cli.queue_adopt.KIND in project.workflow.queue.sources for project in config.load(self.machine).projects.values())

    def adopt(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.run_queue_adopt(self.machine)
        return code, out.getvalue() + err.getvalue()

    def sources(self, project):
        return config.load(self.machine).projects[project].workflow.queue.sources


class Cutover(Adopt):
    def test_pause_then_read_back_then_source_then_remove_in_that_order(self):
        code, _ = self.adopt()
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in self.calls], [("cron", "pause"), ("cron", "remove")])
        self.assertFalse(self.calls[0][2], "the source was on before the pause")
        self.assertTrue(self.calls[1][2], "the source was off when the job was removed")
        for project in ("alpha", "beta"):
            self.assertIn("colleague_review", self.sources(project))
        self.assertIn("card", self.sources("beta"))

    def test_the_source_is_enabled_only_after_the_pause_reads_back(self):
        seen = []
        real = cli.queue_adopt.enable_source
        with mock.patch.object(cli.queue_adopt, "enable_source", lambda path: seen.append(cli.cron_state(JOB)) or real(path)):
            self.adopt()
        self.assertEqual(seen, ["paused"])

    def test_a_crash_before_the_read_back_leaves_the_source_off(self):
        self.crash_on = "pause"
        with self.assertRaises(RuntimeError):
            self.adopt()
        self.assertFalse(self.sources_named())
        self.assertEqual(cli.cron_state(JOB), "scheduled")

    def test_a_pause_that_does_not_read_back_changes_nothing_and_exits_non_zero(self):
        self.pause_sticks = False
        before = self.machine.read_bytes()
        code, text = self.adopt()
        self.assertEqual(code, 1)
        self.assertIn("nothing is changed", text)
        self.assertEqual(self.machine.read_bytes(), before)
        self.assertEqual([c[1] for c in self.calls], ["pause"])
        self.assertEqual(cli.cron_state(JOB), "scheduled")

    def test_an_unreadable_jobs_file_changes_nothing(self):
        self.jobs.write_text("not json")
        before = self.machine.read_bytes()
        code, _ = self.adopt()
        self.assertEqual((code, self.calls, self.machine.read_bytes()), (1, [], before))

    def test_the_cron_job_is_gone_after_the_cutover(self):
        self.adopt()
        self.assertEqual(cli.cron_state(JOB), "absent")
        self.assertEqual(cli.cron_state("harness-tick"), "scheduled")

    def test_pending_drafts_are_kept_and_still_offered(self):
        colleague_reviews.save(self.drafts, [{"pr": 7, "sha": "a" * 40, "status": "pending"}])
        before = self.drafts.read_bytes()
        self.adopt()
        self.assertEqual(self.drafts.read_bytes(), before)
        self.assertEqual(colleague_reviews.load(self.drafts)[0]["pr"], 7)

    def test_an_empty_role_would_lose_the_prompt_so_nothing_is_changed(self):
        self.machine.write_text(MACHINE.replace('role = "roles/review.md"', 'role = ""'))
        before = self.machine.read_bytes()
        code, text = self.adopt()
        self.assertEqual((code, self.calls, self.machine.read_bytes()), (1, [], before))
        self.assertIn("role", text)

    def test_a_crash_after_the_source_leaves_the_job_paused_and_the_next_run_finishes(self):
        self.crash_on = "remove"
        with self.assertRaises(RuntimeError):
            self.adopt()
        self.assertEqual(cli.cron_state(JOB), "paused")
        self.assertIn("colleague_review", self.sources("alpha"))
        self.crash_on = None
        self.assertEqual(self.adopt()[0], 0)
        self.assertEqual(cli.cron_state(JOB), "absent")

    def test_a_job_the_owner_paused_by_hand_is_removed_without_a_second_pause(self):
        self.set_job("paused")
        self.assertEqual(self.adopt()[0], 0)
        self.assertEqual([c[1] for c in self.calls], ["remove"])


class SecondRun(Adopt):
    def test_a_second_run_does_nothing_and_says_so(self):
        self.adopt()
        files, calls = self.machine.read_bytes(), list(self.calls)
        code, text = self.adopt()
        self.assertEqual(code, 0)
        self.assertIn("already adopted", text)
        self.assertEqual((self.machine.read_bytes(), self.calls), (files, calls))

    def test_the_job_switch_of_an_adopted_machine_touches_no_cron_job(self):
        self.adopt()
        self.calls.clear()
        cli.set_controls(self.dir / "controls.json", json.dumps({"jobs": {"review_colleagues": True}}))
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
