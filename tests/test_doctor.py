#!/usr/bin/env python3
"""harness doctor: each check runs against the live system; this file tests the logic around the checks — which
failures stop new cards, the slow model check cached for an hour, and the orchestrator-silence rule."""
import sys
import tempfile
import os
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import doctor  # noqa: E402

NOW = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)


class JsonOutput(unittest.TestCase):
    def test_a_line_on_stderr_does_not_break_the_json_of_stdout(self):
        code, value = doctor.run_json(sys.executable, "-c",
                                      "import sys; print('[1, 2]'); print('shell-init: cwd gone', file=sys.stderr)")
        self.assertEqual((code, value), (0, [1, 2]))

    def test_a_failed_command_gives_its_code_and_the_text_it_printed(self):
        code, value = doctor.run_json(sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)")
        self.assertEqual(code, 3)
        self.assertIn("boom", value)


class Run(unittest.TestCase):
    def test_a_failed_blocking_check_stops_new_cards_and_a_warning_does_not(self):
        checks = [("owner channel", True, lambda: (False, "corkboard missing")),
                  ("watch service", False, lambda: (False, "inactive")),
                  ("tracker", True, lambda: (True, ""))]
        result = doctor.run(checks)
        self.assertEqual([p["name"] for p in result["problems"]], ["owner channel", "watch service"])
        self.assertTrue(result["stop"])
        self.assertFalse(doctor.run(checks[1:])["stop"])

    def test_a_check_that_raises_is_a_failure_not_a_crash(self):
        def boom():
            raise OSError("no such file")
        result = doctor.run([("gh", True, boom)])
        self.assertEqual(result["problems"][0]["detail"], "no such file")


class Cached(unittest.TestCase):
    def test_a_slow_check_runs_once_an_hour_and_a_failure_is_rechecked_after_a_pause(self):
        path = Path(tempfile.mkdtemp()) / "doctor-cache.json"
        calls = []

        def check():
            calls.append(1)
            return len(calls) != 2, "no answer"
        cached = doctor.cached(path, "model", check, timedelta(hours=1), timedelta(minutes=10))
        self.assertEqual(cached(NOW), (True, ""))
        self.assertEqual(cached(NOW + timedelta(minutes=30)), (True, ""))
        self.assertEqual(len(calls), 1)
        self.assertEqual(cached(NOW + timedelta(minutes=61)), (False, "no answer"))
        self.assertEqual(cached(NOW + timedelta(minutes=62)), (False, "no answer"))   # the failure stands, no new call
        self.assertEqual(len(calls), 2)
        self.assertEqual(cached(NOW + timedelta(minutes=72)), (True, ""))
        self.assertEqual(len(calls), 3)


class ProbePools(unittest.TestCase):
    def test_closed_unreadable_and_local_pools_are_never_sent_chat(self):
        from unittest.mock import patch
        from singlepane.accounts.governor import Limits
        from singlepane.accounts.usage import UsageError
        def pool(profile, explicit=False, kind="subscription"):
            return SimpleNamespace(profile=profile, by_name_only=explicit, kind=kind)
        machine = SimpleNamespace(pools={"closed": pool("claude-work"), "broken": pool("claude-personal"),
                                         "local": pool("local-inkling", True, "endpoint"),
                                         "auto-local": pool("local-qwen", False, "endpoint"),
                                         "open": pool("codex")}, limits=Limits())
        def windows(p, now):
            self.assertNotIn(p.kind, ("endpoint",))
            if p.profile == "claude-personal":
                raise UsageError("unreadable")
            return (SimpleNamespace(used_pct=10, resets_at=None),
                    SimpleNamespace(used_pct=100 if p.profile == "claude-work" else 20, resets_at=None))
        with tempfile.TemporaryDirectory() as tmp, patch.object(doctor, "HOME", Path(tmp)), \
                patch.object(doctor, "read_pool", windows, create=True), patch.object(doctor, "sh", return_value=(0, "ok")) as sh:
            self.assertEqual(doctor.pool_model(machine, NOW), (True, ""))
            sh.assert_called_once_with("hermes", "-p", "codex", "chat", "-q", "Reply with the single word: ok", timeout=180)
            del machine.pools["open"]
            self.assertEqual(doctor.pool_model(machine, NOW), (False, "no eligible cloud pool for the model check"))
            self.assertEqual(sh.call_count, 1)


class Silence(unittest.TestCase):
    def task(self, blocked_min_ago, comment_min_ago=None, reason="Need a decision"):
        events = [{"kind": "blocked", "created_at": (NOW - timedelta(minutes=blocked_min_ago)).timestamp(),
                   "payload": {"reason": reason}}]
        comments = [] if comment_min_ago is None else [
            {"author": "default", "created_at": (NOW - timedelta(minutes=comment_min_ago)).timestamp()}]
        return {"task": {"id": "t_1", "status": "blocked", "title": "ACME-7 X"}, "events": events,
                "comments": comments}

    def test_a_block_nobody_answered_for_15_minutes_is_a_problem(self):
        self.assertEqual(doctor.unanswered([self.task(20)], NOW), ["ACME-7 X"])
        own = self.task(20, comment_min_ago=20)
        own["comments"][0]["body"] = "BLOCKED: Need a decision"          # the board's own note of the block
        self.assertEqual(doctor.unanswered([own], NOW), ["ACME-7 X"])

    def test_question_is_keyed_and_updated_for_each_blocked_task(self):
        from unittest.mock import patch
        task = self.task(20)
        task["task"]["id"] = "t_123"
        task["task"]["current_run_id"] = 42
        task["events"][-1]["payload"] = {"reason": "Need a decision"}
        calls = []
        def read(*args):
            return (0, [task["task"]]) if args[2] == "list" else (0, task)
        with patch.object(doctor, "run_json", side_effect=read), patch.object(doctor.approvals, "ask", side_effect=lambda *a, **kw: calls.append((a, kw))):
            doctor.orchestrator_answers()
            doctor.orchestrator_answers()
        self.assertEqual([c[0][0] for c in calls], ["harness:blocked:t_123"] * 2)
        self.assertIn("Need a decision", calls[0][0][2])
        self.assertIn("42", calls[0][0][2])
        self.assertEqual(calls[0][1]["since"], task["events"][-1]["created_at"])

    def test_triage_and_comments_do_not_end_the_report(self):
        triage = self.task(20)
        triage["task"]["status"] = "triage"
        commented = self.task(20, comment_min_ago=10)
        commented["comments"][0]["body"] = "Running the split"
        self.assertEqual(doctor.unanswered([triage, commented], NOW), ["ACME-7 X", "ACME-7 X"])

    def test_a_fresh_or_an_owner_made_block_is_not(self):
        self.assertEqual(doctor.unanswered([self.task(5)], NOW), [])
        self.assertEqual(doctor.unanswered([self.task(60, reason="Stopped by the owner: later")], NOW), [])
        self.assertEqual(doctor.unanswered([self.task(60, reason="Paused by the owner: not now")], NOW), [])


class ProjectRules(unittest.TestCase):
    def test_a_project_repository_without_agents_md_is_a_blocking_problem(self):
        with_rules, without = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (with_rules / "AGENTS.md").write_text("rules")
        projects = [SimpleNamespace(name="a", repo=with_rules), SimpleNamespace(name="b", repo=without)]
        self.assertEqual(doctor.project_rules(projects)(),
                         (False, f"b: no AGENTS.md in {without} (build it: scripts/build-agents-md.py)"))
        self.assertEqual(doctor.project_rules(projects[:1])(), (True, ""))


class Scope(unittest.TestCase):
    def test_the_github_login_is_checked_only_when_a_project_delivers_by_pull_request(self):
        push = SimpleNamespace(name="a", repo="/r", delivery="push")
        pr = SimpleNamespace(name="b", repo="/r", delivery="pr")
        machine = SimpleNamespace(pools={}, owner_channel="telegram", projects={"a": push})
        self.assertNotIn("GitHub login", [name for name, _, _ in doctor.checks(machine)])
        machine.projects["b"] = pr
        self.assertIn("GitHub login", [name for name, _, _ in doctor.checks(machine)])

    def test_the_tracker_check_asks_the_tracker_if_it_is_reachable(self):
        from unittest import mock
        built = SimpleNamespace(reachable=mock.Mock())
        with mock.patch("singlepane.ports.tracker.build", lambda project: built):
            self.assertEqual(doctor.tracker_reachable(SimpleNamespace(name="a"))(), (True, ""))
        built.reachable.assert_called_once_with()

    def test_a_tracker_that_fails_a_call_is_asked_again_before_it_counts_as_down(self):
        from unittest import mock
        pauses = []
        flaky = SimpleNamespace(reachable=mock.Mock(side_effect=[OSError("reset"), OSError("reset"), None]))
        with mock.patch("singlepane.ports.tracker.build", lambda project: flaky):
            check = doctor.tracker_reachable(SimpleNamespace(name="a"), sleep=pauses.append)
            self.assertEqual(check(), (True, ""))
        self.assertEqual(flaky.reachable.call_count, 3)
        self.assertEqual(len(pauses), 2)

        down = SimpleNamespace(reachable=mock.Mock(side_effect=OSError("refused")))
        with mock.patch("singlepane.ports.tracker.build", lambda project: down):
            with self.assertRaisesRegex(OSError, "refused"):
                doctor.tracker_reachable(SimpleNamespace(name="a"), sleep=pauses.append)()
        self.assertEqual(down.reachable.call_count, 3)


class TickPass(unittest.TestCase):
    """A real tick reports each problem and keeps the result; the tab's dry run reads it without probing."""

    def test_a_real_pass_reports_and_a_dry_run_reads_the_last_result(self):
        from unittest import mock
        from singlepane.core import alarms
        from singlepane import cli
        sent = []
        last = Path(tempfile.mkdtemp()) / "last.json"
        failing = [("owner channel", True, lambda: (False, "corkboard missing"))]
        with mock.patch.object(cli, "DOCTOR_LAST", last), mock.patch.object(cli.doctor, "checks", lambda m, c=None: failing), \
                mock.patch.object(alarms, "sink", sent.append):
            real = cli.doctor_pass(None, dry_run=False)
            probed = mock.Mock(side_effect=AssertionError("a dry run must not probe"))
            with mock.patch.object(cli.doctor, "checks", probed):
                shown = cli.doctor_pass(None, dry_run=True)
        self.assertTrue(real["stop"])
        self.assertEqual(shown, real)
        self.assertEqual(sent, ["⛔ harness: owner channel: corkboard missing"])

    def test_a_problem_is_reported_once_until_it_changes_and_its_end_is_reported(self):
        from unittest import mock
        from singlepane.core import alarms
        from singlepane import cli
        sent = []
        last = Path(tempfile.mkdtemp()) / "last.json"
        broken = [("tick timer", False, lambda: (False, "missing"))]
        with mock.patch.object(cli, "DOCTOR_LAST", last), mock.patch.object(alarms, "sink", sent.append):
            with mock.patch.object(cli.doctor, "checks", lambda m, c=None: broken):
                cli.doctor_pass(None, dry_run=False)
                cli.doctor_pass(None, dry_run=False)
            with mock.patch.object(cli.doctor, "checks", lambda m, c=None: []):
                cli.doctor_pass(None, dry_run=False)
                cli.doctor_pass(None, dry_run=False)
        self.assertEqual(sent, ["⛔ harness: tick timer: missing", "✅ harness: исправлено: tick timer"])


class OrchestratorReviewLimit(unittest.TestCase):
    OLD = ("By `extra.kind`:\n- `review_limit`: the reviewer stopped at the round limit.\n  Grant a round and unblock.\n"
           "- `repeat`: the same block came back.\n")

    def skill(self, text):
        import tempfile
        folder = tempfile.mkdtemp(prefix="harness-skill-")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = Path(folder) / "SKILL.md"
        path.write_text(text)
        return path

    def test_the_check_installs_the_shipped_entry_over_the_old_block_instruction(self):
        skill = self.skill(self.OLD)
        self.assertEqual(doctor.orchestrator_review_limit(skill), (True, ""))
        text = skill.read_text()
        self.assertIn("singlepane kanban decide <run> --fix N --accepted N --separate N", text)
        self.assertNotIn("Grant a round and unblock", text)
        self.assertIn("- `repeat`: the same block came back.", text)       # the neighbours stay
        self.assertTrue(skill.with_name("SKILL.md.before-review-limit").is_file())
        self.assertEqual(skill.with_name("SKILL.md.before-review-limit").read_text(), self.OLD)

    def test_a_second_pass_changes_nothing(self):
        skill = self.skill(self.OLD)
        doctor.orchestrator_review_limit(skill)
        once = skill.read_text()
        self.assertEqual(doctor.orchestrator_review_limit(skill), (True, ""))
        self.assertEqual(skill.read_text(), once)

    def test_a_skill_with_no_review_limit_entry_gets_it_appended(self):
        skill = self.skill("# Orchestrator\n\nSome text.\n")
        self.assertEqual(doctor.orchestrator_review_limit(skill), (True, ""))
        self.assertTrue(skill.read_text().startswith("# Orchestrator\n\nSome text.\n"))
        self.assertIn("singlepane kanban decide", skill.read_text())

    def test_install_puts_the_shipped_entry_into_the_skill(self):
        from singlepane import cli
        skill = self.skill(self.OLD)
        self.assertEqual(cli.install_orchestrator_skill(skill), 0)
        self.assertIn("singlepane kanban decide <run>", skill.read_text())
        self.assertEqual(cli.install_orchestrator_skill("/nonexistent/SKILL.md"), 0)

    def test_no_orchestrator_skill_on_this_machine_is_not_a_problem(self):
        self.assertEqual(doctor.orchestrator_review_limit("/nonexistent/SKILL.md"), (True, ""))

    def test_a_skill_that_cannot_be_written_is_reported(self):
        skill = self.skill(self.OLD)
        skill.parent.chmod(0o500)
        self.addCleanup(skill.parent.chmod, 0o700)
        if os.access(skill.parent, os.W_OK):
            self.skipTest("the directory stays writable (root)")
        ok, why = doctor.orchestrator_review_limit(skill)
        self.assertFalse(ok)
        self.assertIn("SKILL.md", why)


class DeprecatedMergeKeys(unittest.TestCase):
    def project(self, name, approval, is_set=True):
        return SimpleNamespace(name=name, merge_approval=approval, merge_approval_set=is_set)

    def test_the_old_keys_are_reported_where_they_are_set_whatever_their_value(self):
        import json
        controls = Path(tempfile.mkdtemp()) / "controls.json"
        controls.write_text(json.dumps({"approvals": {"merge": "auto"},
                                        "per_project": {"b": {"approvals": {"merge": "ask"}}}}))
        ok, detail = doctor.deprecated_merge_keys(
            [self.project("a", "run_review"), self.project("b", "github"), self.project("c", "github", False)], controls)()
        self.assertFalse(ok)
        for part in ("a: merge_approval = 'run_review'", "b: merge_approval = 'github'",
                     "all projects: approvals.merge = 'auto'", "b: approvals.merge = 'ask'"):
            self.assertIn(part, detail)
        self.assertNotIn("c: merge_approval", detail)

    def test_the_old_key_is_reported_even_when_the_workflow_sets_the_new_one(self):
        missing = Path(tempfile.mkdtemp()) / "none.json"
        project = self.project("a", "run_review")
        project.workflow = SimpleNamespace(layer=lambda path: "project a")
        self.assertFalse(doctor.deprecated_merge_keys([project], missing)()[0])

    def test_nothing_is_reported_without_old_keys(self):
        missing = Path(tempfile.mkdtemp()) / "none.json"
        self.assertEqual(doctor.deprecated_merge_keys([self.project("a", "github", False)], missing)()[0], True)


if __name__ == "__main__":
    unittest.main()
