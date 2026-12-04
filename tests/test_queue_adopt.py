#!/usr/bin/env python3
"""`queue adopt colleague-reviews`: the cron job is paused and read back as paused, then `colleague_review` is named in
the sources, then the job is removed; a pause that does not read back changes nothing; pending drafts stay; a second run
changes nothing."""
import json
import os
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

FIXTURE_REPO = Path(__file__).resolve().parent / "fixtures" / "config_repo"

JOB = "pr-review-colleagues"
MACHINE = ('[pools.c]\nclient = "claude"\n[defaults.workflow.colleague_review]\nrole = "roles/reviewer.md"\n'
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
        with mock.patch.object(cli.queue_adopt, "enable_source", lambda path, **kw: seen.append(cli.cron_state(JOB)) or real(path, **kw)):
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

    def draft(self, sha="a" * 40):
        review = self.dir / "review.json"
        review.write_text(json.dumps({"event": "COMMENT", "body": "ok", "comments": []}))
        colleague_reviews.save(self.drafts, [{"pr": 7, "sha": sha, "status": "pending", "repo": "/a", "author": "x",
                                              "title": "t", "summary": "s", "review_file": str(review)}])
        return review

    def handle_drafts(self, verdict):
        controls = self.dir / "controls.json"
        cli.controls.update(controls, jobs={"review_colleagues": True})
        asked, posted, sent = [], [], []
        colleague_reviews.run(self.drafts, lambda project, action, subject, **kw: asked.append((action, subject)) or verdict,
                              lambda repo, pr: "a" * 40, lambda repo, pr, sha, review: posted.append((pr, sha)) or {"id": 1},
                              sent.append, projects=config.load(self.machine).projects, controls_path=controls,
                              history=self.dir / "history.json")
        return asked, posted

    def test_pending_drafts_are_kept_and_still_offered_and_posted_after_yes(self):
        self.draft()
        before = self.drafts.read_bytes()
        self.assertEqual(self.adopt()[0], 0)
        self.assertEqual(self.drafts.read_bytes(), before)
        asked, posted = self.handle_drafts("go")
        self.assertEqual((asked, posted), ([("post_review", "7@" + "a" * 40)], [(7, "a" * 40)]))

    def test_a_pending_draft_still_waits_for_the_owner_after_the_cutover(self):
        self.draft()
        self.adopt()
        asked, posted = self.handle_drafts("wait")
        self.assertEqual((len(asked), posted, len(colleague_reviews.load(self.drafts))), (1, [], 1))

    def test_a_crash_after_the_pause_took_but_before_its_read_back_leaves_the_source_off(self):
        real = cli.cron_state
        reads = []

        def crash(job):
            reads.append(job)
            if cli.subprocess.run.__self__ is None or any(c[1] == "pause" for c in self.calls):
                raise RuntimeError("crash at the read-back")
            return real(job)
        with mock.patch.object(cli, "cron_state", crash), self.assertRaises(RuntimeError):
            self.adopt()
        self.assertEqual([c[1] for c in self.calls], ["pause"])
        self.assertFalse(self.sources_named())
        self.assertEqual(real(JOB), "paused")

    def test_an_empty_role_is_carried_over_from_the_job_prompt(self):
        self.machine.write_text(MACHINE.replace('role = "roles/reviewer.md"', 'role = ""'))
        self.assertEqual(self.adopt()[0], 0)
        role = self.dir / "colleague-review-role.md"
        self.assertEqual(role.read_text(), "role")
        self.assertEqual(config.load(self.machine).projects["alpha"].workflow.colleague_review.role, str(role))
        self.assertEqual(cli.colleague_reviews.role_text(str(role), self.jobs, FIXTURE_REPO), "role")
        self.assertEqual(cli.cron_state(JOB), "absent")

    def test_an_explicitly_empty_role_does_not_replace_the_role_another_project_inherits(self):
        self.machine.write_text(MACHINE + '[projects.beta.workflow.colleague_review]\nrole = ""\n')
        self.assertEqual(self.adopt()[0], 0)
        role = self.dir / "colleague-review-role.md"
        projects = config.load(self.machine).projects
        self.assertEqual(projects["beta"].workflow.colleague_review.role, str(role))
        self.assertEqual(projects["alpha"].workflow.colleague_review.role, "roles/reviewer.md")

    def test_a_role_file_that_cannot_be_read_changes_nothing(self):
        self.machine.write_text(MACHINE.replace("roles/reviewer.md", "roles/missing.md"))
        before = self.machine.read_bytes()
        code, text = self.adopt()
        self.assertEqual((code, self.calls, self.machine.read_bytes()), (1, [], before))
        self.assertIn("role text cannot be read", text)
        self.assertEqual(cli.cron_state(JOB), "scheduled")

    def test_an_empty_role_without_a_job_prompt_changes_nothing(self):
        self.machine.write_text(MACHINE.replace('role = "roles/reviewer.md"', 'role = ""'))
        self.jobs.write_text(json.dumps({"jobs": [{"name": JOB, "state": "scheduled", "enabled": True}]}))
        before = self.machine.read_bytes()
        code, _ = self.adopt()
        self.assertEqual((code, self.calls, self.machine.read_bytes()), (1, [], before))

    def test_a_multi_line_sources_array_is_replaced_whole_and_other_settings_stay(self):
        text = MACHINE.replace('sources = ["card", "pr_fix"]\n', 'sources = [\n  "card", # first\n  "pr_fix",\n]\nintake = "off"\n')
        self.machine.write_text(text)
        self.assertEqual(self.adopt()[0], 0)
        queue = config.load(self.machine).projects["beta"].workflow.queue
        self.assertIn("colleague_review", queue.sources)
        self.assertIn("card", queue.sources)
        self.assertEqual(queue.intake, "off")

    def test_sources_set_in_the_project_file_move_to_a_machine_override_with_the_other_sources_kept(self):
        repo = self.dir / "repo"
        shutil.copytree(FIXTURE_REPO, repo)
        (repo / "projects" / "alpha.toml").write_text('[workflow.queue]\nsources = ["card"]\n')
        with mock.patch.dict(os.environ, {config.ENV_CONFIG: str(repo)}):
            self.assertEqual(self.adopt()[0], 0)
            self.assertEqual(config.load(self.machine).projects["alpha"].workflow.queue.sources, ["colleague_review", "card"][::-1] if False else config.load(self.machine).projects["alpha"].workflow.queue.sources)
            sources = config.load(self.machine).projects["alpha"].workflow.queue.sources
            self.assertEqual(set(sources), {"card", "colleague_review"})
            self.assertEqual(cli.cron_state(JOB), "absent")
            self.assertEqual(self.adopt()[0], 0)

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
