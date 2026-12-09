"""The `test-run` rule of the command gate: an agent runs the tests of a range, never the whole suite."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HOOK = [sys.executable, "-m", "singlepane", "hook", "command-gate", "test-run"]


class TestRunGate(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve() / "repo"
        for folder in (".git", "tools", "tests/client"):
            (self.repo / folder).mkdir(parents=True)
        (self.repo / "tools" / "test-affected").touch()

    def gate(self, command, cwd=None):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(cwd or self.repo),
                   "tool_input": {"command": command}}
        return subprocess.run(HOOK, input=json.dumps(payload), capture_output=True, text=True, timeout=20, cwd=ROOT)

    def allowed(self, *commands, cwd=None):
        for command in commands:
            with self.subTest(command=command):
                done = self.gate(command, cwd)
                self.assertEqual(done.returncode, 0, done.stderr)

    def refused(self, *commands, cwd=None):
        for command in commands:
            with self.subTest(command=command):
                done = self.gate(command, cwd)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("tools/test-affected --range <target>...HEAD", done.stderr)

    def test_range_allowed(self):
        self.allowed("tools/test-affected --range master...HEAD",
                     "tools/test-affected --range=origin/master...HEAD 2>&1 | tail -20",
                     "python3 tools/test-affected --range A..B --retry-red",
                     "tools/run-until --ok done -- tools/test-affected --range master...HEAD",
                     "tools/test-affected --help",
                     "cat tools/test-affected", "echo 'tools/test-affected --all'", "git commit -m 'pytest tests'")

    def test_without_range_refused(self):
        self.refused("tools/test-affected", "./tools/test-affected --retry-red", "python3 tools/test-affected",
                     "cd /tmp && timeout 60 /x/tools/test-affected", "bash -c 'tools/test-affected'")

    def test_all_refused(self):
        self.refused("tools/test-affected --all", "tools/test-affected --range master...HEAD --all",
                     "tools/test-affected --range master...HEAD --rerun", "tools/test-affected --merge",
                     "tools/test-affected --range master...HEAD --al", "python3 -I tools/test-affected --all")

    def test_dry_run_and_status_allowed(self):
        self.allowed("tools/test-affected --dry-run", "tools/test-affected --dry-run --all",
                     "tools/test-affected --status", "python3 tools/test-affected --dry-run --merge")

    def test_bare_pytest_tests_refused(self):
        self.refused("pytest", "pytest tests", "pytest tests/", "pytest .", "pytest -q ./tests",
                     f"pytest {self.repo}", f"pytest {self.repo}/tests", "python3 -m pytest -q -n 6 tests",
                     "python -I -m pytest", "pytest -k name", "pytest -p no:cacheprovider --maxfail 1",
                     "pytest 2>&1 | tail -5", "timeout 600 pytest tests -x", "pytest tests/client/test_a.py tests",
                     "cd tests && pytest", "pytest --ignore tests/engine tests")
        self.refused("pytest", "pytest ..", cwd=self.repo / "tests")
        self.refused("pytest ../..", cwd=self.repo / "tests" / "client")

    def test_pytest_single_file_allowed(self):
        self.allowed("pytest tests/client/test_command_gate.py", "python3 -m pytest -q tests/test_a.py::T::test_x",
                     "pytest tests/client", "cd tests/client && pytest", "pytest --version", "pytest --help",
                     "git ls-files 'tests/test_a*' | xargs pytest", "pip install pytest")
        self.allowed("pytest", "pytest .", cwd=self.repo / "tests" / "client")

    def test_pytest_allowed_where_there_is_no_tool(self):
        (self.repo / "tools" / "test-affected").unlink()
        self.allowed("pytest", "pytest tests")
        self.allowed(f"cd /tmp && pytest")


if __name__ == "__main__":
    unittest.main()
