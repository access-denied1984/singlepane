#!/usr/bin/env python3
"""`harness controls set`: the desktop tab's change lands in the controls file, and a job that is a Hermes cron job
(the colleagues' PR review) is paused or resumed with it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import controls  # noqa: E402
from singlepane.settings import workflow  # noqa: E402


class Set(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"
        self.calls = []
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        self.patcher = mock.patch.object(cli.subprocess, "run", side_effect=lambda argv, **kw: self.calls.append(argv) or ok)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_switching_the_colleague_review_on_resumes_its_cron_job_and_off_pauses_it(self):
        cli.set_controls(self.path, json.dumps({"jobs": {"review_colleagues": True}}))
        self.assertTrue(controls.load(self.path)["jobs"]["review_colleagues"])
        self.assertEqual(self.calls[-1], ["hermes", "cron", "resume", "pr-review-colleagues"])
        cli.set_controls(self.path, json.dumps({"jobs": {"review_colleagues": False}}))
        self.assertEqual(self.calls[-1], ["hermes", "cron", "pause", "pr-review-colleagues"])

    def test_cron_stays_on_until_all_projects_are_off_and_reset_is_applied(self):
        projects = {n: SimpleNamespace(workflow=workflow.build(project={}, project_name=n)) for n in 'ab'}
        def change(value):
            cli.set_controls(self.path, json.dumps(value), projects)
            return self.calls[-1][2]
        self.assertEqual(change({'project': 'a', 'jobs': {'review_colleagues': True}}), 'resume')
        self.assertEqual(change({'project': 'b', 'jobs': {'review_colleagues': True}}), 'resume')
        self.assertEqual(change({'project': 'a', 'jobs': {'review_colleagues': False}}), 'resume')
        self.assertEqual(change({'project': 'b', 'reset': ['jobs.review_colleagues']}), 'pause')
        self.assertEqual(change({'jobs': {'review_colleagues': True}}), 'resume')
        self.assertEqual(change({'project': 'b', 'jobs': {'review_colleagues': False}}), 'pause')

    def test_other_changes_touch_no_cron_job(self):
        cli.set_controls(self.path, json.dumps({"approvals": {"merge": "auto"}, "queue": []}))
        self.assertEqual(self.calls, [])

    def test_a_bad_change_writes_nothing_and_says_why(self):
        with self.assertRaises(controls.ControlsError):
            cli.set_controls(self.path, json.dumps({"jobs": {"review_colleagues": "on"}}))
        with self.assertRaises(controls.ControlsError):
            cli.set_controls(self.path, "not json")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.calls, [])


    def test_project_limit_cli_show_and_reset(self):
        machine = self.path.parent / "machine.toml"
        machine.write_text('[pools.c]\nclient = "claude"\n[projects.a]\nrepo = "/a"\nkey = "A"\ndelivery = "push"\n'
                           '[projects.b]\nrepo = "/b"\nkey = "B"\ndelivery = "push"\n')
        from contextlib import redirect_stdout
        from io import StringIO
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["--config", str(machine), "controls", "set", json.dumps({"project": "a", "max_active": 1})]), 0)
            output.seek(0); output.truncate()
            self.assertEqual(cli.main(["--config", str(machine), "controls", "show", "--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["effective"]["a"]["max_active"], 1)
        self.assertIsNone(result["effective"]["b"]["max_active"])
        self.assertEqual(result["max_active_limit"], cli.modes.MAX_ACTIVE)

    def test_project_cli_show_and_reject_unknown_project(self):
        machine = self.path.parent / "machine.toml"
        machine.write_text('[pools.c]\nclient = "claude"\n[projects.a]\nrepo = "/a"\nkey = "A"\ndelivery = "push"\n'
                           '[projects.b]\nrepo = "/b"\nkey = "B"\ndelivery = "push"\n')
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["--config", str(machine), "controls", "set", json.dumps({"project": "a", "approvals": {"merge": "auto"}})]), 0)
            output.seek(0); output.truncate()
            self.assertEqual(cli.main(["--config", str(machine), "controls", "show", "--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["projects"], ["a", "b"])
        self.assertEqual(result["per_project"]["a"]["approvals"]["merge"], "auto")
        self.assertEqual(result["effective"]["a"]["approvals"]["merge"], "auto")
        self.assertEqual(result["effective"]["b"]["approvals"]["merge"], "ask")
        before = self.path.read_text()
        with redirect_stderr(StringIO()):
            self.assertEqual(cli.main(["--config", str(machine), "controls", "set", json.dumps({"project": "unknown", "jobs": {"pr_fixes": False}})]), 2)
        self.assertEqual(self.path.read_text(), before)


class FixSwitch(unittest.TestCase):
    def test_fix_pr_starts_nothing_while_review_fixes_are_off(self):
        d = Path(tempfile.mkdtemp())
        machine_file = d / "machine.toml"
        machine_file.write_text('[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\ndelivery = "push"\n')
        controls.update(d / "controls.json", jobs={"pr_fixes": False})
        with mock.patch.object(cli.kanban_run, "fix_pr") as fix_pr:
            self.assertEqual(cli.main(["--config", str(machine_file), "kanban", "fix-pr", "x", "7"]), 0)
        fix_pr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
