#!/usr/bin/env python3
"""Every command's help builds under every Python the harness runs on (Hermes runs it with its own 3.14)."""
import glob
import subprocess
import sys
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent / "harness"
PYTHONS = sorted({sys.executable, *glob.glob(str(Path.home() / ".hermes/tools/python-*/bin/python3"))})
COMMANDS = [[], ["status"], ["report"], ["tick"], ["mode", "set"], ["mode", "show"], ["notify"], ["controls"], ["controls", "show"],
            ["controls", "set"], ["stop"], ["stop-all"], ["start"], ["tracker", "epics"], ["tracker", "cards"], ["kanban"], ["kanban", "start"], ["kanban", "list"]]


class Help(unittest.TestCase):
    def test_help_of_every_command(self):
        for python in PYTHONS:
            for command in COMMANDS:
                with self.subTest(python=python, command=command):
                    done = subprocess.run([python, "-I", str(HARNESS), *command, "--help"], capture_output=True,
                                          text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
