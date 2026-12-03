#!/usr/bin/env python3
"""Every command's help builds under every Python the harness runs on (Hermes runs it with its own 3.14)."""
import glob
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Isolated mode drops the working directory and PYTHONPATH from the import path: name the repository.
ENTRY = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from singlepane.cli import main; sys.exit(main())"
PYTHONS = sorted({sys.executable, *glob.glob(str(Path.home() / ".hermes/tools/python-*/bin/python3"))})
COMMANDS = [[], ["status"], ["report"], ["tick"], ["reconcile"], ["timer"], ["mode", "set"], ["mode", "show"], ["notify"], ["controls"], ["controls", "show"],
            ["controls", "set"], ["stop"], ["stop-all"], ["start"], ["tracker", "epics"], ["tracker", "cards"], ["kanban"], ["kanban", "start"], ["kanban", "list"], ["architect-split"], ["board-requeue"], ["weekly-report"], ["hook"]]


class Help(unittest.TestCase):
    def test_help_of_every_command(self):
        for python in PYTHONS:
            for command in COMMANDS:
                with self.subTest(python=python, command=command):
                    done = subprocess.run([python, "-I", "-c", ENTRY, *command, "--help"], capture_output=True,
                                          text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
