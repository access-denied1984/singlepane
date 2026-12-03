#!/usr/bin/env python3
"""`harness architect-split`: a too-big card goes to the architect detached from the caller (a webhook session ends
at once), and the owner gets a corkboard note when the draft exists, or a failure note when it does not."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ArchitectSplit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.calls = self.tmp / "calls"
        hermes = bin_dir / "hermes"
        hermes.write_text(f"""#!/bin/sh
echo "$*" >> {self.calls}
[ "$1 $2" = "kanban show" ] && echo '{{"task": {{"body": "Scope: a, b, c"}}, "comments": []}}'
exit 0
""")
        hermes.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HARNESS_SPLIT_DIR": str(self.tmp / "s"),
                    "PYTHONPATH": str(ROOT)}

    def run_split(self, architect, args=("t_1a", "ACME-9", "too many mechanisms"), env=None):
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-m", "singlepane", "architect-split", *args], capture_output=True,
                              text=True, env={**self.env, "HARNESS_ARCHITECT": architect, **(env or {})}, timeout=20)
        return done, time.monotonic() - started

    def wait_for(self, text):
        for _ in range(60):
            if self.calls.exists() and text in self.calls.read_text():
                return True
            time.sleep(0.1)
        return False

    def test_the_caller_returns_at_once_and_the_owner_hears_when_the_draft_is_written(self):
        draft = self.tmp / "s" / "split.md"
        gate = self.tmp / "gate"
        wait = f"i=0; while [ ! -e {gate} ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done"
        done, _ = self.run_split(f"sh -c '{wait}; echo cards > {draft}' --")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(draft.exists())
        gate.touch()
        self.assertIn("architect started for ACME-9", done.stdout)
        self.assertIn("Scope: a, b, c", (self.tmp / "s" / "card.md").read_text())
        self.assertIn("too many mechanisms", (self.tmp / "s" / "brief.md").read_text())
        self.assertTrue(self.wait_for("corkboard add ACME-9: черновик"))
        self.assertIn("--dedupe-key harness:split:t_1a", self.calls.read_text())
        self.assertIn("--kind yes_no", self.calls.read_text())
        self.assertIn(f"file://{draft}", self.calls.read_text())

    def test_new_draft_requests_a_fresh_question(self):
        from unittest.mock import patch
        from singlepane.core import architect_split
        folder = self.tmp / "draft"
        folder.mkdir()
        (folder / "brief.md").write_text("brief")
        (folder / "split.md").write_text("new cards")
        with patch.object(architect_split.subprocess, "run"), patch.object(architect_split.approvals, "ask") as ask:
            architect_split.finish(folder, "ACME-9", "t_1a", environ={"HARNESS_ARCHITECT": "true"})
        self.assertTrue(ask.call_args.kwargs["fresh"])

    def test_the_brief_takes_language_and_limits_from_the_project(self):
        self.run_split("true")
        brief = (self.tmp / "s" / "brief.md").read_text()
        self.assertIn("project's card language", brief)
        self.assertIn("card_max_lines", brief)
        self.assertIn("singlepane project-setting", brief)
        self.assertNotIn("in English", brief)
        self.assertNotIn("agent-playbook", brief)

    def test_no_draft_tells_the_owner_it_failed(self):
        self.run_split("true")
        self.assertTrue(self.wait_for("architect не написал"))

    def test_the_architect_gets_the_brief_path_as_its_argument(self):
        seen = self.tmp / "arg"
        self.run_split(f"sh -c 'echo \"$1\" > {seen}' --")
        for _ in range(50):
            if seen.exists() and seen.read_text():
                break
            time.sleep(0.1)
        self.assertEqual(seen.read_text().strip(), str(self.tmp / "s" / "brief.md"))

    def test_without_an_override_the_architect_is_hermes_chat_on_sonnet(self):
        env = {k: v for k, v in self.env.items() if k != "HARNESS_ARCHITECT"}
        subprocess.run([sys.executable, "-m", "singlepane", "architect-split", "t_1a", "ACME-9", "why"],
                       capture_output=True, text=True, env=env, timeout=20)
        self.assertTrue(self.wait_for("chat -m sonnet -s architect -q Split ACME-9"))

    def test_the_architect_runs_as_the_machine_not_as_the_worker(self):
        seen = self.tmp / "env"
        self.run_split(f"sh -c 'env > {seen}' --", env={"HERMES_HOME": "/w/profiles/x", "HERMES_KANBAN_TASK": "t_9"})
        for _ in range(50):
            if seen.exists() and seen.read_text():
                break
            time.sleep(0.1)
        names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
        self.assertEqual({n for n in names if n.startswith("HERMES_")}, set())

    def test_a_bad_task_id_or_wrong_argument_count_is_refused(self):
        done, _ = self.run_split("true", args=("nope", "ACME-9", "why"))
        self.assertEqual(done.returncode, 2)
        self.assertIn("not a task id", done.stderr)
        done, _ = self.run_split("true", args=("t_1a", "ACME-9"))
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
