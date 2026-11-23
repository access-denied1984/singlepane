#!/usr/bin/env python3
"""architect-split: a too-big card goes to the architect detached from the caller (a webhook session ends at
once), and the owner gets a corkboard note when the draft exists, or a failure note when it does not."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "architect-split"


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
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HARNESS_SPLIT_DIR": str(self.tmp / "s")}

    def run_split(self, architect):
        started = time.monotonic()
        done = subprocess.run(["bash", str(SCRIPT), "t_1a", "ACME-9", "too many mechanisms"], capture_output=True,
                              text=True, env={**self.env, "HARNESS_ARCHITECT": architect}, timeout=20)
        return done, time.monotonic() - started

    def wait_for(self, text):
        for _ in range(60):
            if self.calls.exists() and text in self.calls.read_text():
                return True
            time.sleep(0.1)
        return False

    def test_the_caller_returns_at_once_and_the_owner_hears_when_the_draft_is_written(self):
        draft = self.tmp / "s" / "split.md"
        done, took = self.run_split(f"sh -c 'sleep 1; echo cards > {draft}' --")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(took, 1.0)
        self.assertIn("Scope: a, b, c", (self.tmp / "s" / "card.md").read_text())
        self.assertIn("too many mechanisms", (self.tmp / "s" / "brief.md").read_text())
        self.assertTrue(self.wait_for("corkboard add ACME-9: черновик"))

    def test_the_brief_takes_language_and_limits_from_the_project(self):
        self.run_split("true")
        brief = (self.tmp / "s" / "brief.md").read_text()
        self.assertIn("project's card language", brief)
        self.assertIn("card_max_lines", brief)
        self.assertNotIn("in English", brief)

    def test_no_draft_tells_the_owner_it_failed(self):
        self.run_split("true")
        self.assertTrue(self.wait_for("architect не написал"))


if __name__ == "__main__":
    unittest.main()
