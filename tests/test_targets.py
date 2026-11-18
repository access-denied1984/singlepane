#!/usr/bin/env python3
"""Delivery target resolution against an isolated local origin."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import git_tools  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class DeliveryTarget(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="harness-target-")).resolve()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.origin = self.directory / "origin.git"
        git(self.directory, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = self.directory / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "base.txt").write_text("base\n")
        git(self.repo, "add", "base.txt")
        git(self.repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "base")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "origin", "main")

    def test_release_pattern_fetches_and_picks_highest_numeric_version(self):
        git(self.repo, "branch", "release-9.12", "main")
        git(self.repo, "branch", "release-10.2", "main")
        git(self.repo, "push", "-q", "origin", "release-9.12", "release-10.2")
        self.assertEqual(git_tools.resolve_target(self.repo, "release-*"),
                         ("release-10.2", "origin/release-10.2"))

    def test_fixed_target_does_not_require_fetch(self):
        self.assertEqual(git_tools.resolve_target(self.repo, "main"), ("main", "main"))


if __name__ == "__main__":
    unittest.main()
