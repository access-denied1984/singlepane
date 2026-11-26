#!/usr/bin/env python3
"""What the briefs tell agents about tests: the worker runs the tests of its files, the reviewer none; the
project check is the harness's, once, before the merge."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.core import kanban_run  # noqa: E402
from agent_harness.settings import config  # noqa: E402

VERIFY = ".venv/bin/python -m pytest -q tests"
PROJECT = config.Project(name="acme", repo="/r", key="ACME", verify=VERIFY)
S = {"worktree": "/r/.worktrees/a", "branch": "feat/a", "base_sha": "abc1234", "worker": "codex",
     "reviewer": "claude-personal", "ref": "ACME-1", "assessment": "/tmp/a.json"}
PR = {"number": 5, "title": "t", "headRefName": "feat/a", "baseRefName": "master", "threads": []}


def asks_for_the_full_check(text):
    lines = [line for line in text.splitlines() if VERIFY in line or "project check" in line.lower()]
    return [line for line in lines if "harness runs" not in line]


class Briefs(unittest.TestCase):
    def briefs(self):
        yield "card", kanban_run.brief(PROJECT, {"body": "## Goal\nx", "title": "x"}, S)
        yield "fix", kanban_run.fix_brief(PROJECT, PR, S)
        yield "sync", kanban_run.sync_brief(PROJECT, PR, S, "conflict", "a.py")
        yield "merges", "\n".join(kanban_run.merge_steps({**S, "merging": [{"branch": "b", "number": 6, "conflicts": ["a.py"]}]}))

    def test_no_brief_asks_an_agent_to_run_the_project_check(self):
        for name, text in self.briefs():
            with self.subTest(brief=name):
                self.assertEqual(asks_for_the_full_check(text), [])

    def test_the_briefs_that_name_tests_say_who_runs_what(self):
        for name, text in self.briefs():
            if name == "merges":
                continue
            with self.subTest(brief=name):
                self.assertIn(kanban_run.tests_line(VERIFY), text)

    def test_the_tests_line_names_the_split(self):
        line = kanban_run.tests_line(VERIFY)
        self.assertIn("only the tests of the files you changed", line)
        self.assertIn("reviewer runs no tests", line)
        self.assertIn(f"harness runs the project check `{VERIFY}`", line)

    def test_a_check_fix_asks_for_the_failing_tests_not_the_check(self):
        self.assertNotIn("check again", kanban_run.RERUN)
        self.assertIn("failed", kanban_run.RERUN)


if __name__ == "__main__":
    unittest.main()
