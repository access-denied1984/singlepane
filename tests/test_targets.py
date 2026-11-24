#!/usr/bin/env python3
"""Delivery target resolution against an isolated local origin."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.adapters.github import git_tools  # noqa: E402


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

    def push(self, *names):
        for name in names:
            git(self.repo, "branch", name, "main")
        git(self.repo, "push", "-q", "origin", *names)

    def test_day_month_release_names_are_dates_not_numbers(self):
        # release-05-12 (5 December) is newer than release-26-11 although 5 < 26
        self.push("release-19-11", "release-26-11", "release-05-12")
        self.assertEqual(git_tools.resolve_target(self.repo, "release-*", today=date(2026, 12, 3))[0], "release-05-12")

    def test_a_release_across_the_new_year_is_the_newest(self):
        # branches are cut ahead of their date (release-26-11 exists on 19 November): January after December
        self.push("release-29-12", "release-05-01", "release-05-12")
        self.assertEqual(git_tools.resolve_target(self.repo, "release-*", today=date(2027, 1, 3))[0], "release-05-01")
        self.assertEqual(git_tools.resolve_target(self.repo, "release-*", today=date(2026, 12, 20))[0], "release-05-01")

    def test_fixed_target_does_not_require_fetch(self):
        self.assertEqual(git_tools.resolve_target(self.repo, "main"), ("main", "main"))


if __name__ == "__main__":
    unittest.main()
