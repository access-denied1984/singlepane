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
from agent_harness import cli  # noqa: E402
from agent_harness.core import controls  # noqa: E402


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


class FixSwitch(unittest.TestCase):
    def test_fix_pr_starts_nothing_while_review_fixes_are_off(self):
        d = Path(tempfile.mkdtemp())
        machine_file = d / "machine.toml"
        machine_file.write_text('[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\n')
        controls.update(d / "controls.json", jobs={"pr_fixes": False})
        with mock.patch.object(cli.kanban_run, "fix_pr") as fix_pr, \
                mock.patch.object(cli.config, "SHARED_PATH", d / "none.toml"):
            self.assertEqual(cli.main(["--config", str(machine_file), "kanban", "fix-pr", "x", "7"]), 0)
        fix_pr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
