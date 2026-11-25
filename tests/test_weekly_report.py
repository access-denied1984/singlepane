#!/usr/bin/env python3
"""`harness weekly-report`: the week's spend report, three groupings, written to one file per day and machine."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class WeeklyReport(unittest.TestCase):
    def test_it_writes_three_groupings_of_the_seven_day_report_to_the_days_file(self):
        from agent_harness.core import weekly_report
        calls = []

        def fake_main(argv):
            calls.append((argv, os.environ.get("TZ")))
            print("rows " + " ".join(argv))
            return 0

        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.object(weekly_report, "report_main", fake_main), \
                    mock.patch.object(weekly_report.socket, "gethostname", return_value="box.lan"):
                path = weekly_report.run(Path(raw), ["--config", "m.toml"], now=weekly_report.datetime(2026, 11, 22, 9, 5,
                                         tzinfo=weekly_report.timezone.utc))
            self.assertEqual(path, Path(raw) / ".hermes" / "harness-reports" / "2026-11-22-box.txt")
            text = path.read_text()
        self.assertEqual([c[0] for c in calls], [
            ["--config", "m.toml", "report", "--days", "7"],
            ["--config", "m.toml", "report", "--days", "7", "--by", "role,effort"],
            ["--config", "m.toml", "report", "--days", "7", "--by", "role,model,pool"]])
        self.assertEqual({c[1] for c in calls}, {"UTC"})
        self.assertEqual(text.splitlines()[0], "# 2026-11-22 09:05:00 UTC, last 7 days")
        self.assertEqual([l for l in text.splitlines() if l.startswith("##")],
                         ["## by pool, model", "## by role, effort", "## by role, model, pool"])
        self.assertIn("rows --config m.toml report --days 7 --by role,effort", text)

    def test_a_failing_report_lands_in_the_file(self):
        from agent_harness.core import weekly_report

        def fake_main(argv):
            print("harness: no config", file=sys.stderr)
            return 2

        with tempfile.TemporaryDirectory() as raw, mock.patch.object(weekly_report, "report_main", fake_main):
            path = weekly_report.run(Path(raw), [])
            self.assertIn("harness: no config", path.read_text())

    def test_the_command_is_wired_and_prints_the_file(self):
        with tempfile.TemporaryDirectory() as raw:
            env = {**os.environ, "HOME": raw, "PYTHONPATH": str(ROOT)}
            done = subprocess.run([sys.executable, "-m", "agent_harness", "weekly-report"], capture_output=True,
                                  text=True, env=env, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            written = Path(done.stdout.strip())
            self.assertEqual(written.parent, Path(raw) / ".hermes" / "harness-reports")
            self.assertIn("## by role, model, pool", written.read_text())


if __name__ == "__main__":
    unittest.main()
