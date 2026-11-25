#!/usr/bin/env python3
"""`harness board-requeue <task id>`: move a triage board task back to the work pool through the Hermes database
function `specify` ends with, run on the interpreter Hermes itself runs on."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class BoardRequeue(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "hermes"
        launcher = self.home / "hermes-agent" / ".hermes" / "bin" / "hermes"
        launcher.parent.mkdir(parents=True)
        self.args = self.tmp / "args"
        self.fake_python = self.tmp / "python3"
        self.fake_python.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a" >> {self.args}; done\n'
                                    f'echo "$(tail -1 {self.args}): todo"\n')
        self.fake_python.chmod(0o755)
        launcher.write_text(f"#!/bin/sh\nexec {self.fake_python} -I -c 'import os' \"$@\"\n")
        self.env = {**os.environ, "HERMES_HOME": str(self.home), "PYTHONPATH": str(ROOT)}

    def run_cmd(self, *args, env=None):
        return subprocess.run([sys.executable, "-m", "agent_harness", "board-requeue", *args], capture_output=True,
                              text=True, env=env or self.env, timeout=20)

    def test_it_runs_hermes_python_isolated_with_the_requeue_code_and_the_task_id(self):
        done = self.run_cmd("t_1a")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "t_1a: todo")
        lines = self.args.read_text().splitlines()
        self.assertEqual(lines[0], "-I")
        self.assertEqual(lines[1], "-c")
        code = "\n".join(lines[2:-1])
        self.assertIn("specify_triage_task(conn, sys.argv[1], author='orchestrator')", code)
        self.assertIn(f"sys.path.insert(0, '{self.home}/hermes-agent')", code)
        self.assertEqual(lines[-1], "t_1a")

    def test_a_bad_task_id_or_argument_count_is_refused(self):
        done = self.run_cmd("nope")
        self.assertEqual((done.returncode, "not a task id" in done.stderr), (2, True))
        self.assertEqual(self.run_cmd().returncode, 2)

    def test_no_hermes_python_is_a_clear_failure(self):
        (self.home / "hermes-agent" / ".hermes" / "bin" / "hermes").write_text("#!/bin/sh\necho nothing\n")
        done = self.run_cmd("t_1a")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no Hermes python", done.stderr)


if __name__ == "__main__":
    unittest.main()
