#!/usr/bin/env python3
"""pre-push: every pushed commit is by anon <anon@localhost> and dated in UTC, whatever the remote."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "pre-push"
ZERO = "0" * 40


class PrePush(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="playbook-prepush-")).resolve()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git("init", "-q", "-b", "master")
        self.counter = 0

    def git(self, *args, env=None):
        result = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, env=env or self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, name="anon", mail="anon@localhost", date="2026-01-01T00:00:00+0000", committer=None):
        self.counter += 1
        (self.repo / f"f{self.counter}").write_text(str(self.counter))
        self.git("add", "-A")
        c_name, c_mail = committer or (name, mail)
        env = dict(self.env, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=mail, GIT_COMMITTER_NAME=c_name,
                   GIT_COMMITTER_EMAIL=c_mail, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        self.git("commit", "-q", "--no-verify", "-m", f"c{self.counter}", env=env)
        return self.git("rev-parse", "HEAD")

    def push(self, sha, remote_sha=ZERO):
        line = f"refs/heads/master {sha} refs/heads/master {remote_sha}\n"
        return subprocess.run(["sh", str(HOOK), "origin", "https://example.invalid/owner/config-repo.git"],
                              cwd=self.repo, input=line, capture_output=True, text=True, env=self.env)

    def test_anon_utc_history_accepted(self):
        self.commit()
        result = self.push(self.commit())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deleting_a_branch_accepted(self):
        sha = self.commit()
        line = f"(delete) {ZERO} refs/heads/old {sha}\n"
        result = subprocess.run(["sh", str(HOOK), "origin", "x"], cwd=self.repo, input=line, capture_output=True,
                                text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_foreign_author_or_committer_refused(self):
        someone = ("Someone", "someone@example.invalid")
        for author, committer in ((someone, None), (("anon", "anon@localhost"), someone),
                                  (("anon", "real@example.invalid"), None)):
            with self.subTest(author=author, committer=committer):
                self.setUp()
                result = self.push(self.commit(name=author[0], mail=author[1], committer=committer))
                self.assertEqual(result.returncode, 1)
                self.assertIn("anon <anon@localhost>", result.stderr)

    def test_non_utc_date_refused(self):
        self.commit()
        result = self.push(self.commit(date="2026-01-01T03:00:00+0100"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("+0000", result.stderr)

    def test_only_new_commits_are_checked(self):
        old = self.commit(name="Someone", mail="someone@example.invalid")
        result = self.push(self.commit(), remote_sha=old)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
